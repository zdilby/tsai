"""Select optional evidence locally. Never shorten the question or the saved target."""
import hashlib
import re

from backend import writing_limits as limits

TARGET = 26000


def scope(section_id=None, marker=None):
    if marker is not None:
        return f"image/{section_id}/" + hashlib.sha256(marker.encode()).hexdigest()
    return f"section/{section_id}" if section_id else "article"


def intent(message):
    if re.search(r"跨章|前后文|[上下](?:一|一个)?[章节段]|第[零一二三四五六七八九十百千\d]+[章节段]|其[他它][章节段]|前文|后文|全篇|前后矛盾|一致性", message):
        return "跨章核对"
    if re.search("史料|史实|来源|出处|参考资料|核实|查证|考证|事实|时间|日期|具体|数据|何时", message):
        return "事实核查"
    if re.search("风格|措辞|文风|语气|润色|节奏|表达|仿写|句式|写法", message):
        return "写法"
    return "追问" if len(message) <= 24 else "写作"


def query_terms(text):
    if len(text) <= limits.QUERY:
        return text
    # Keep both ends (often question and title), plus representative middle terms.
    mid = len(text)//2
    return text[:950] + " " + text[mid-175:mid+175] + " " + text[-690:]


def structure(rows, section, message):
    i = next((n for n,r in enumerate(rows) if str(r["id"]) == str(section.get("id"))), None)
    if i is None:
        return []
    numbers = sorted(set(range(min(3,len(rows)))) | set(range(max(0,len(rows)-3),len(rows))) |
                     set(range(max(0,i-7),min(len(rows),i+8))))
    toc = []
    for n in numbers:
        if n and n-1 not in numbers:
            toc.append("…")
        toc.append(f"{n+1}. {rows[n]['heading'][:64]}" + ("（当前）" if n==i else ""))
    abridged = len(numbers) < len(rows) or any(len(rows[n]["heading"])>64 for n in numbers)
    notice = "（节选）" if abridged else ""
    blocks = [(f"全篇目录与位置 · 第{i+1}/{len(rows)}段{notice}", "\n".join(toc))]
    if i+1 < len(rows):
        nxt = rows[i+1]
        blocks.append(("下一段规划", nxt["heading"][:100] + "\n" + (nxt.get("sub_outline") or "")[:450]))
    if intent(message) == "跨章核对":
        digits = "零一二三四五六七八九"
        def named(n):
            name = (digits[n] if n < 10 else (("" if n<20 else digits[n//10]) + "十" +
                    (digits[n%10] if n%10 else "")) if n < 100 else str(n))
            return re.search(f"第({n}|{name})[章节段]", message)
        def rank(pair):
            j,r = pair
            hit = named(j+1) or (r["heading"] and r["heading"] in message)
            adjacent = (j == i+1 and "下" in message) or (j == i-1 and "上" in message)
            return not hit, not adjacent, abs(j-i)
        others = [(j,r) for j,r in enumerate(rows) if j != i and r.get("content") and r["status"]!="archived"]
        for j,r in sorted(others,key=rank)[:2]:
            text = r["content"]
            excerpt = text if len(text)<=1200 else text[:600]+"\n…\n"+text[-590:]
            blocks.append((f"跨章核对 · 第{j+1}段 {r['heading'][:60]}（只读）",excerpt))
    return blocks


def fit(core, system, blocks, *, mode="写作", budget=TARGET):
    """Return only supplied evidence in the receipt. Trim auxiliary material first."""
    size = len(core)+len(system)
    limits.check_prompt(core,system)
    priorities = {"写法":["作者","风格","最近"], "事实核查":["文献","最近"], "跨章核对":["跨章","目录","前文"],
                  "追问":["最近","目录","前文"], "写作":["前文","文献","作者"]}
    def rank(block):
        return next((i for i,key in enumerate(priorities[mode]) if key in block[0]), 5)
    used, reduced, pieces = [], [], []
    for label,text in sorted(blocks, key=rank):
        if not text:
            continue
        header = f"\n\n【{label}】\n"
        room = min(budget, TARGET) - size - len(header)
        if label.startswith("前文"):
            room = min(room, limits.SECTION)
        if len(text) > room or label.endswith("（节选）"):
            reduced.append(label)
        if len(text) > room:
            if room < 120:
                continue
            if label.startswith(("前文","最近")):
                text = "…" + text[-(room-1):]
            else:
                text = text[:room-1]+"…"
        pieces.append(header + text)
        size += len(header)+len(text)
        used.append({"label":label, "size":len(text), "snippet":text[:140]})
    return "".join(pieces), {"intent":mode, "used":used, "reduced":reduced}
