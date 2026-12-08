"""原稿 (.docx) 本文の [n] 形式の引用を、Mendeley Cite の引用に置き換える。

Mendeley Cite は引用を次の 2 か所に保存している（実物の docx で確認した形式）:
  1. 本文: コンテンツコントロール (w:sdt)。w:tag の値が
     "MENDELEY_CITATION_v3_" + base64(引用 JSON)
  2. word/webextensions/webextension*.xml のプロパティ MENDELEY_CITATIONS
     （引用 JSON に citationTag を足したものの配列）
引用 JSON の citationItems[].itemData は CSL-JSON。ここに Ref_app の文献情報を入れる。
"""
import base64
import copy
import html
import json
import random
import re
import uuid
import zipfile

from lxml import etree

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
WE = "http://schemas.microsoft.com/office/webextensions/webextension/2010/11"
NS = {"w": W, "we": WE}
TAG_PREFIX = "MENDELEY_CITATION_v3_"
CITE_RE = re.compile(r"\[(\d+(?:\s*[-–,]\s*\d+)*)\]")
ID_NAMESPACE = uuid.UUID("6f2a6a52-3c1e-4d1e-9a51-0d6c1c6e2b11")  # Ref_app 用の固定値


def w(tag):
    return f"{{{W}}}{tag}"


def _plain(text):
    text = re.sub(r"<[^>]+>", "", str(text or ""))
    return " ".join(html.unescape(text).split())


def parse_numbers(inner):
    """'1–3, 5' → [1, 2, 3, 5]"""
    nums = []
    for part in inner.split(","):
        part = part.strip()
        m = re.fullmatch(r"(\d+)\s*[-–]\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            nums.extend(range(a, b + 1))
        else:
            nums.append(int(part))
    return nums


def entry_id(entry):
    key = (entry.get("doi") or "").lower() or _plain(entry.get("title", "")).lower()
    return str(uuid.uuid5(ID_NAMESPACE, key))


def entry_to_item(entry):
    item_id = entry_id(entry)
    data = {"type": "article-journal", "id": item_id, "title": _plain(entry.get("title", ""))}
    authors = []
    for a in entry.get("authors", []):
        family, given = _plain(a.get("last", "")), _plain(a.get("first", ""))
        if family or given:
            authors.append({"family": family or given, "given": given if family else "",
                            "parse-names": False, "dropping-particle": "", "non-dropping-particle": ""})
    if authors:
        data["author"] = authors
    for key, src in (("container-title", "journal"), ("container-title-short", "short_journal"),
                     ("DOI", "doi"), ("volume", "vol")):
        val = _plain(entry.get(src, ""))
        if val:
            data[key] = val
    if entry.get("doi"):
        data["URL"] = f"https://doi.org/{entry['doi']}"
    p1, p2 = _plain(entry.get("page1", "")), _plain(entry.get("page2", ""))
    if p1 or p2:
        data["page"] = f"{p1}-{p2}" if p1 and p2 else (p1 or p2)
    year = _plain(entry.get("year", ""))
    if year.isdigit():
        data["issued"] = {"date-parts": [[int(year)]]}
    return {"id": item_id, "itemData": data, "isTemporary": False}


def make_citation(numbers, entries, text):
    cit = {
        "citationID": f"MENDELEY_CITATION_{uuid.uuid4()}",
        "properties": {"noteIndex": 0},
        "isEdited": False,
        "manualOverride": {"isManuallyOverridden": False, "citeprocText": text, "manualOverrideText": ""},
        "citationItems": [entry_to_item(entries[n - 1]) for n in numbers],
    }
    raw = json.dumps(cit, ensure_ascii=False, separators=(",", ":"))
    tag = TAG_PREFIX + base64.b64encode(raw.encode("utf-8")).decode("ascii")
    return cit, tag


def _run_text(run):
    return "".join(t.text or "" for t in run.findall("w:t", NS))


def _set_run_text(run, text):
    ts = run.findall("w:t", NS)
    for t in ts[1:]:
        run.remove(t)
    t = ts[0]
    t.text = text
    t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")


def _plain_run(run):
    """テキストだけを持つ run か（タブ・改行・図などを含む run は分割しない）"""
    allowed = (w("rPr"), w("t"), w("lastRenderedPageBreak"))
    return all(child.tag in allowed for child in run) and run.find("w:t", NS) is not None


def _convert_paragraph(p, entries, citations, problems):
    """段落内の [n] を sdt に置き換える。置き換えた数を返す。"""
    count = 0
    skip = 0  # 段落の先頭から数えて、変換できなかった引用の数（変換済みは run でなくなるので数に入らない）
    while True:
        runs = [c for c in p if c.tag == w("r")]
        pieces, pos = [], 0
        for r in runs:
            t = _run_text(r)
            pieces.append((pos, pos + len(t), r))
            pos += len(t)
        full = "".join(_run_text(r) for r in runs)
        m = None
        for i, cand in enumerate(CITE_RE.finditer(full)):
            if i < skip:
                continue
            covered = [x for x in pieces if x[0] < cand.end() and x[1] > cand.start()]
            numbers = parse_numbers(cand.group(1))
            bad = [n for n in numbers if not 1 <= n <= len(entries)]
            if bad:
                problems.append(f"リストに無い番号 {bad}: {cand.group(0)}")
            elif not all(_plain_run(x[2]) for x in covered):
                problems.append(f"書式の都合で変換できない引用: {cand.group(0)}")
            else:
                m = cand
                break
            skip += 1
        if not m:
            return count
        covered = [x for x in pieces if x[0] < m.end() and x[1] > m.start()]
        first_start, first_run = covered[0][0], covered[0][2]
        last_start, last_run = covered[-1][0], covered[-1][2]
        # 引用の書式は "[" を含む run（周りの本文と同じ書式）に合わせる
        rpr = first_run.find("w:rPr", NS)

        before = _run_text(first_run)[: m.start() - first_start]
        after = _run_text(last_run)[m.end() - last_start:]
        anchor_index = p.index(first_run)
        if after:
            tail = copy.deepcopy(last_run)
            _set_run_text(tail, after)
            p.insert(p.index(last_run) + 1, tail)
        # 引用部分の run と、その間にある要素（校正記号など）を取り除く
        start_i, end_i = p.index(first_run), p.index(last_run)
        between = list(p)[start_i:end_i + 1]
        for el in between:
            if el.tag in (w("bookmarkStart"), w("bookmarkEnd")):
                continue  # ブックマークは残す
            p.remove(el)
        insert_at = anchor_index
        if before:
            head = copy.deepcopy(first_run)
            _set_run_text(head, before)
            p.insert(insert_at, head)
            insert_at += 1

        cit, tag = make_citation(numbers, entries, m.group(0))
        sdt = etree.Element(w("sdt"))
        sdt_pr = etree.SubElement(sdt, w("sdtPr"))
        if rpr is not None:
            sdt_pr.append(copy.deepcopy(rpr))
        etree.SubElement(sdt_pr, w("tag")).set(w("val"), tag)
        etree.SubElement(sdt_pr, w("id")).set(w("val"), str(random.randint(-2**31, 2**31 - 1)))
        content = etree.SubElement(sdt, w("sdtContent"))
        r = etree.SubElement(content, w("r"))
        if rpr is not None:
            r.append(copy.deepcopy(rpr))
        t = etree.SubElement(r, w("t"))
        t.text = m.group(0)
        p.insert(insert_at, sdt)

        citations.append({**cit, "citationTag": tag})
        count += 1


def convert(docx_in, docx_out, entries, stop_heading="References"):
    """docx_in の本文（stop_heading の段落より前）の [n] を Mendeley Cite の引用に変える。
    戻り値: (変換した引用の数, 問題点のリスト)"""
    with zipfile.ZipFile(docx_in) as zin:
        names = zin.namelist()
        doc = etree.fromstring(zin.read("word/document.xml"))
        we_name = next((n for n in names if re.fullmatch(r"word/webextensions/webextension\d*\.xml", n)
                        and b"MENDELEY" in zin.read(n)), None)
        we_xml = etree.fromstring(zin.read(we_name)) if we_name else None

    if we_xml is None:
        raise ValueError("この Word ファイルでは Mendeley Cite がまだ使われていません。"
                         "Word で Mendeley Cite を開き、引用スタイルを選んで保存してから変換してください。")

    body = doc.find("w:body", NS)
    citations, problems = [], []
    for p in body.iter(w("p")):
        text = "".join(t.text or "" for t in p.iter(w("t"))).strip()
        if text == stop_heading or text.startswith(stop_heading + " "):
            break
        if p.getparent().tag == w("sdtContent"):
            continue  # 既に Mendeley Cite の引用の中
        _convert_paragraph(p, entries, citations, problems)

    # webextension のプロパティを書き換える（古い引用データは捨てる）
    props = we_xml.find("we:properties", NS)
    prop = next((x for x in props.findall("we:property", NS) if x.get("name") == "MENDELEY_CITATIONS"), None)
    if prop is None:
        prop = etree.SubElement(props, f"{{{WE}}}property", name="MENDELEY_CITATIONS")
    prop.set("value", json.dumps(citations, ensure_ascii=False, separators=(",", ":")))

    replaced = {
        "word/document.xml": etree.tostring(doc, xml_declaration=True, encoding="UTF-8", standalone=True),
        we_name: etree.tostring(we_xml, xml_declaration=True, encoding="UTF-8", standalone=True),
    }
    with zipfile.ZipFile(docx_in) as zin, zipfile.ZipFile(docx_out, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            zout.writestr(info, replaced.get(info.filename, zin.read(info.filename)))
    return len(citations), problems


if __name__ == "__main__":
    import sys
    if len(sys.argv) != 4:
        print("usage: python -m core.mendeley_converter <Ref_app のリスト> <原稿.docx> <出力.docx>")
        sys.exit(1)
    with open(sys.argv[1], encoding="utf-8") as f:
        data = json.load(f)
    entries = data["entries"] if isinstance(data, dict) else data
    n, probs = convert(sys.argv[2], sys.argv[3], entries)
    print(f"{n} 件の引用を変換しました")
    for x in probs:
        print("  注意:", x)
