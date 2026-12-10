"""과목 데이터(JSON)를 클리닉 템플릿에 넣어 아티팩트용 HTML을 만든다.

사용법: python build_clinic.py <subject.json> <out.html> [--pylib <esprima가 설치된 폴더>] [--no-run]

- 데이터를 검사해 오류가 있으면 멈추고, 경고는 출력만 한다.
- 코드 문제의 모범 코드(run.sol)를 실제로 실행해 의도한 출력(run.out)을 확인한다. out이 없으면 실행 결과로 채운다.
  --no-run이면 건너뛴다.
- esprima를 불러올 수 있으면 페이지 안의 스크립트 문법도 검사한다.
"""
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.stdout.reconfigure(encoding="utf-8")
HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "..", "assets", "clinic_template.html")
KNOWN_TOOLS = {"matrix"}
# 페이지의 RUNNERS 키. 여기 없는 언어는 페이지에서 실행하지 않는다(run 없이 code만)
KNOWN_RUNNERS = {"js", "pyodide"}
# 페이지의 parseAns가 읽는 꼴: 수, 분수, 소수, [1 2; 3 4], (1, 2, 3), "x = 3"
ANS_OK = re.compile(r"^(?:[^=]*=\s*)?[\[(]?\s*-?\d+(?:[./]-?\d+)?(?:[\s,;]+-?\d+(?:[./]-?\d+)?)*\s*[\])]?$")
DEPENDENT = re.compile(r"위 문제|앞 문제|앞의 (예제|문제|실험)|같은 조건|같은 행렬|이전 문제")
# 강의 자료의 번호 참조(question-rules.md 1절 1번). 문제·보기·힌트에 있으면 오류. 해설(e)은 검사하지 않는다
# build_guide.py의 LECTURE_REF와 같게 유지한다
LECTURE_REF = re.compile(r"(?:식|수식|알고리즘|그림|표|예제|정리|정의)\s*\(?\d+[.-]\d+\)?|라인\s*\d+")
# 이름 없이 괄호만 남은 식 번호 "(5.23)". 좌표·소수와 헷갈릴 수 있어 경고만 한다($…$ 수식 밖만 본다)
BARE_EQNO = re.compile(r"(?<![\w)])\(\d+\.\d+\)(?!\s*[,^_])")


INLINE_MATH = re.compile(r"(?<![\\$])\$(?!\$)([^$]+?)(?<!\\)\$")
SENTENCE_END = re.compile(r"(?<=[.?!])\s+|(?<=다\.)|(?<=요\.)|<br\s*/?>")
# 한 문장에 등호 식이 이만큼 있으면 블록으로 빼라고 경고한다
EQ_PER_SENTENCE = 3


def math_layout_warn(s):
    """문장 안 수식이 블록으로 빠져야 하는 꼴이면 경고 문구를, 아니면 None을 돌려준다."""
    s = re.sub(r"<(pre|code)[^>]*>[\s\S]*?</\1>", "", s, flags=re.I)
    s = re.sub(r"\$\$[\s\S]*?\$\$", " ", s)
    for m in INLINE_MATH.finditer(s):
        if "\\begin{" in m.group(1):
            return f"행렬·정렬 수식이 문장 안($…$)에 있습니다. 문장에서 빼서 $$…$$ 블록으로 두세요: ${m.group(1)[:40]}$"
    for sent in SENTENCE_END.split(s):
        eqs = [m.group(1) for m in INLINE_MATH.finditer(sent or "") if re.search(r"(?<![<>!\\])=", m.group(1))]
        if len(eqs) >= EQ_PER_SENTENCE:
            return f"한 문장에 등호 식이 {len(eqs)}개 이어져 있습니다. $$\\begin{{aligned}}…$$ 블록으로 빼고 설명과 나누세요: {sent.strip()[:60]}"
    return None


def validate(d):
    errs, warns = [], []
    for k in ("title", "role", "units", "concepts", "questions"):
        if k not in d:
            errs.append(f"'{k}' 항목이 없습니다")
    if errs:
        return errs, warns
    units, concepts = d["units"], d["concepts"]
    for cid, v in concepts.items():
        if "." not in cid or cid.split(".", 1)[0] not in units:
            errs.append(f"개념 id '{cid}'는 '<단원 키>.<이름>' 꼴이고 단원 키가 units에 있어야 합니다")
        if not (isinstance(v, list) and len(v) == 2 and all(isinstance(x, str) and x for x in v)):
            errs.append(f"개념 '{cid}'는 [이름, 노트 요약] 꼴이어야 합니다")
    seen, used = set(), set()
    for i, q in enumerate(d["questions"]):
        tag = q.get("id", f"#{i}")
        if not q.get("id"):
            errs.append(f"{tag}: id가 없습니다 (기록이 id에 묶이므로 한번 정한 id는 바꾸지 않습니다)")
        elif q["id"] in seen:
            errs.append(f"{tag}: id가 중복됩니다")
        seen.add(q.get("id"))
        if q.get("c") not in concepts:
            errs.append(f"{tag}: 개념 '{q.get('c')}'가 concepts에 없습니다")
        used.add(q.get("c"))
        if not q.get("q"):
            errs.append(f"{tag}: 문제 글(q)이 없습니다")
        t = q.get("t")
        if t == "mc":
            o, a = q.get("o"), q.get("a")
            if not (isinstance(o, list) and 2 <= len(o) <= 5 and all(o)):
                errs.append(f"{tag}: 보기(o)는 2~5개여야 합니다")
            elif len(set(o)) != len(o):
                errs.append(f"{tag}: 같은 보기가 있습니다")
            if not (isinstance(a, int) and isinstance(o, list) and 0 <= a < len(o)):
                errs.append(f"{tag}: 정답(a)은 보기 인덱스(0부터)여야 합니다")
            if not q.get("e"):
                warns.append(f"{tag}: 해설(e)이 없습니다")
        elif t == "open":
            if not isinstance(q.get("a"), str) or not q["a"]:
                errs.append(f"{tag}: 서술형 모범 답안(a)이 없습니다")
            alts = q.get("alts")
            if alts is not None and not (isinstance(alts, list) and all(isinstance(x, str) and x for x in alts)):
                errs.append(f"{tag}: alts(다른 인정 답안)는 문자열 목록이어야 합니다")
            elif re.search(r"다른 (방법|예|풀이)|해도 (됩니다|된다)|넣어도|구해도", q.get("a", "")) and not alts:
                warns.append(f"{tag}: 모범 답안에 다른 갈래의 답이 섞여 있는지 확인하세요. 같은 점수를 받는 다른 근거는 alts로 뺍니다")
        elif t == "short":
            ans = q.get("ans")
            keys = ans if isinstance(ans, list) else [ans]
            if not keys or not all(isinstance(k, str) and k.strip() for k in keys):
                errs.append(f"{tag}: 단답형 정답(ans)은 문자열이나 문자열 목록이어야 합니다")
            elif not all(ANS_OK.match(re.sub(r"[−‐-―﹣－]", "-", k.strip())) for k in keys):
                warns.append(f"{tag}: 정답 {keys}가 수·행렬 꼴이 아니라 글자 그대로 비교합니다")
            if not q.get("e"):
                warns.append(f"{tag}: 풀이·해설(e)이 없습니다")
        elif t == "table":
            e2, w2 = validate_table(q, tag)
            errs += e2
            warns += w2
        else:
            errs.append(f"{tag}: t는 'mc', 'short', 'open', 'table' 중 하나여야 합니다")
        hints = q.get("hints")
        if hints is not None and not (isinstance(hints, list) and all(isinstance(h, str) and h for h in hints)):
            errs.append(f"{tag}: hints는 문자열 목록이어야 합니다")
        if q.get("work") not in (None, "photo", "text"):
            errs.append(f"{tag}: work는 'photo' 또는 'text'여야 합니다")
        texts = [q.get("q", "")] + (q.get("o") or []) + (hints or []) + [q.get("e", "") if t in ("mc", "short") else q.get("a", "")] + (q.get("alts") or []) + ([q.get("e", "")] if t == "table" else [])
        for s in texts:
            if not isinstance(s, str):
                continue
            # 코드 안의 '$'는 수식이 아니다(MathJax는 <pre>, <code> 안을 건너뛴다)
            for code in re.findall(r"<pre[^>]*>([\s\S]*?)</pre>", s, re.I):
                if "<" in re.sub(r"</?code[^>]*>", "", code, flags=re.I):
                    warns.append(f"{tag}: <pre> 안의 '<'는 HTML 태그로 읽힙니다. 코드의 <, >, &는 &lt; &gt; &amp;로 쓰세요: {code[:50]}")
            if len(re.findall(r"(?<!\\)\$", re.sub(r"<(pre|code)[^>]*>[\s\S]*?</\1>", "", s, flags=re.I))) % 2:
                warns.append(f"{tag}: '$' 개수가 홀수라 수식이 깨질 수 있습니다: {s[:50]}")
                break
        # 식과 문장 나누기(question-rules.md 1절 7번). 보기·힌트는 한 줄이라 보지 않는다
        prose = [q.get("q", "")] + [q.get("e", "") if t in ("mc", "short") else q.get("a", "")] + (q.get("alts") or []) + ([q.get("e", "")] if t == "table" else [])
        for s in prose:
            if not isinstance(s, str):
                continue
            w = math_layout_warn(s)
            if w:
                warns.append(f"{tag}: {w}")
                break
        f = q.get("fig")
        if f is not None:
            if not isinstance(f, dict) or not (f.get("svg") or f.get("src")):
                errs.append(f"{tag}: fig에는 svg나 src가 있어야 합니다")
            elif not f.get("alt"):
                errs.append(f"{tag}: fig.alt(그림 설명)가 없습니다. Claude는 채점·검토 때 이 설명으로만 그림을 압니다")
        if DEPENDENT.search(q.get("q", "")):
            warns.append(f"{tag}: 다른 문제에 기대는 표현이 있는지 확인하세요: {q['q'][:60]}")
        shown = [q.get("q")] + list(q.get("o") or []) + list(q.get("hints") or [])
        for s in shown:
            if not isinstance(s, str):
                continue
            m = LECTURE_REF.search(s)
            if m:
                errs.append(f"{tag}: 문제·보기·힌트에 강의 자료 번호 '{m.group(0)}'가 있습니다. 번호 대신 식·조건·절차를 문제 안에 직접 적으세요(번호는 해설에만): {s[:60]}")
                continue
            m = BARE_EQNO.search(re.sub(r"\$[^$]*\$", "", s))
            if m:
                warns.append(f"{tag}: 식 번호로 보이는 '{m.group(0)}'가 있습니다. 식 번호면 지우세요: {s[:60]}")
        run = q.get("run")
        if q.get("code") or run is not None:
            if not (d.get("profile") or {}).get("code"):
                errs.append(f"{tag}: code/run 문제는 profile.code(언어)가 있어야 합니다")
            if t not in ("open", "short"):
                errs.append(f"{tag}: code/run은 서술형(open, 코드 작성)이나 단답형(short, 출력 맞히기)에만 씁니다")
        if run is not None:
            if not (isinstance(run, dict) and (isinstance(run.get("sol"), str) or isinstance(run.get("out"), str))):
                errs.append(f"{tag}: run은 {{\"sol\": 모범 코드, \"out\": 의도한 출력, \"stdin\": 입력}} 꼴이고 sol이나 out이 있어야 합니다")
            elif t == "open" and not ((d.get("profile") or {}).get("code") or {}).get("run"):
                warns.append(f"{tag}: 이 과목은 실행기(profile.code.run)가 없어 학생 코드의 출력을 비교하지 못합니다. 의도한 출력만 보여 줍니다")
    for cid in concepts:
        if cid not in used:
            warns.append(f"개념 '{cid}'에 문제가 없습니다 (기억 되살리기 카드로만 나옵니다)")
    prof = d.get("profile") or {}
    pl = prof.get("photoLimit")
    if pl is not None and not (isinstance(pl, dict) and isinstance(pl.get("n"), int) and isinstance(pl.get("of"), int) and 0 <= pl["n"] < pl["of"]):
        errs.append("profile.photoLimit는 {\"n\": 2, \"of\": 5}처럼 n < of인 정수여야 합니다")
    if set(prof.get("genTypes") or []) - {"mc", "short", "open", "table"}:
        errs.append("profile.genTypes에는 'mc', 'short', 'open', 'table'만 쓸 수 있습니다")
    ta = prof.get("tableAlias")
    if ta is not None and not (isinstance(ta, dict) and all(isinstance(v, list) and all(isinstance(x, str) for x in v) for v in ta.values())):
        errs.append("profile.tableAlias는 {\"T\": [\"참\", \"t\"]}처럼 대표 값 → 같이 인정할 표기 목록이어야 합니다")
    tools = set(prof.get("tools") or [])
    if tools - KNOWN_TOOLS:
        errs.append(f"알 수 없는 도구: {sorted(tools - KNOWN_TOOLS)} (쓸 수 있는 것: {sorted(KNOWN_TOOLS)})")
    code = prof.get("code")
    if code is not None:
        if not (isinstance(code, dict) and isinstance(code.get("lang"), str) and code["lang"]):
            errs.append("profile.code는 {\"lang\": \"python\", \"run\": \"pyodide\"}처럼 lang(highlight.js 언어 이름)이 있어야 합니다")
        elif code.get("run") not in (None, *KNOWN_RUNNERS):
            errs.append(f"profile.code.run은 {sorted(KNOWN_RUNNERS)} 중 하나이거나 없어야 합니다(없으면 실행하지 않음)")
    guide = d.get("guide")
    if guide is not None:
        # build_guide.py가 쓴 guide_map.json: {"url": 가이드 주소, "map": {개념 id: {"label", "anchor"}}}
        gm = guide.get("map") if isinstance(guide, dict) else None
        if not isinstance(gm, dict) or not all(isinstance(v, dict) and v.get("label") for v in gm.values()):
            errs.append("guide는 build_guide.py가 쓴 guide_map.json 꼴({\"url\": …, \"map\": {개념 id: {\"label\": …}}})이어야 합니다")
        else:
            bad = [c for c in gm if c not in concepts]
            if bad:
                errs.append(f"guide.map에 클리닉에 없는 개념 id가 있습니다: {bad}")
            if not guide.get("url"):
                warns.append("guide.url이 없어 가이드 링크가 나오지 않습니다. 가이드를 게시한 뒤 guide.json에 url을 적고 가이드를 다시 빌드하세요")
    return errs, warns


TB_MAX_ROWS, TB_MAX_COLS = 40, 12  # 템플릿의 TB_MAX와 같게


def validate_table(q, tag):
    """표 문제(t: table) 검사. 칸: 문자열(주어진 칸), {"a": 정답}(정답 칸), {}/{"ph": 안내}(자유 칸)"""
    errs, warns = [], []
    t = q.get("table")
    if not isinstance(t, dict) or not isinstance(t.get("head"), list) or not isinstance(t.get("rows"), list):
        return [f"{tag}: table은 {{\"head\": [...], \"rows\": [[...], ...]}} 꼴이어야 합니다"], warns
    head, rows = t["head"], t["rows"]
    if not head or len(head) > TB_MAX_COLS:
        errs.append(f"{tag}: table.head는 칸 1~{TB_MAX_COLS}개여야 합니다")
    if not rows or len(rows) > TB_MAX_ROWS:
        errs.append(f"{tag}: table.rows는 줄 1~{TB_MAX_ROWS}개여야 합니다")
    if any(not isinstance(r, list) or len(r) != len(head) for r in rows):
        errs.append(f"{tag}: table.rows의 모든 줄은 칸 수가 head와 같아야 합니다({len(head)}칸)")
        return errs, warns
    kinds = {"given": 0, "key": 0, "free": 0}
    keys = []
    for c in head + [x for r in rows for x in r]:
        if isinstance(c, (int, float)) or isinstance(c, str) and c != "":
            kinds["given"] += 1
        elif c is None or c == "" or isinstance(c, dict) and "a" not in c:
            kinds["free"] += 1
            if isinstance(c, dict) and set(c) - {"ph"}:
                errs.append(f"{tag}: 자유 칸에는 ph(안내 글)만 쓸 수 있습니다: {c}")
        elif isinstance(c, dict):
            a = c["a"] if isinstance(c["a"], list) else [c["a"]]
            if not a or not all(isinstance(x, (str, int, float)) and str(x).strip() for x in a):
                errs.append(f"{tag}: 정답 칸의 a는 문자열이나 문자열 목록이어야 합니다: {c}")
            kinds["key"] += 1
            keys.append([str(x) for x in a])
            if set(c) - {"a", "ph"}:
                errs.append(f"{tag}: 정답 칸에는 a와 ph만 쓸 수 있습니다: {c}")
        else:
            errs.append(f"{tag}: 표 칸은 문자열, {{\"a\": …}}, {{}} 가운데 하나여야 합니다: {c!r}")
    ch = t.get("choices")
    if ch is not None:
        if not (isinstance(ch, list) and 2 <= len(ch) <= 6 and all(isinstance(x, str) and x.strip() for x in ch)):
            errs.append(f"{tag}: table.choices는 값 2~6개의 문자열 목록이어야 합니다")
        else:
            norm = lambda x: re.sub(r"\s", "", str(x)).lower()
            bad = [k[0] for k in keys if not any(norm(x) in map(norm, ch) for x in k)]
            if bad:
                errs.append(f"{tag}: 정답 칸 값 {sorted(set(bad))[:5]}이 choices {ch}에 없습니다(학생이 넣을 수 없음)")
            if any(isinstance(c, dict) and c.get("ph") for c in [x for r in rows for x in r]):
                warns.append(f"{tag}: choices가 있으면 본문 칸은 단추라 ph(안내 글)가 보이지 않습니다")
    g = t.get("grow")
    if g is not None and not (isinstance(g, dict) and set(g) <= {"rows", "cols"} and all(isinstance(v, bool) for v in g.values())):
        errs.append(f"{tag}: table.grow는 {{\"rows\": true, \"cols\": false}} 꼴이어야 합니다")
    pk = t.get("pick")
    if pk is not None:
        a = pk.get("a") if isinstance(pk, dict) else None
        if not (isinstance(a, list) and all(isinstance(i, int) and 0 <= i < len(rows) for i in a)):
            errs.append(f"{tag}: table.pick은 {{\"label\": …, \"a\": [본문 줄 번호(0부터)]}} 꼴이어야 합니다")
    note = t.get("note")
    if note is not None and not (note is True or isinstance(note, str) and note.strip()):
        errs.append(f"{tag}: table.note는 true 또는 안내 글이어야 합니다")
    grow = isinstance(g, dict) and (g.get("rows") or g.get("cols"))
    if not kinds["key"] and not kinds["free"] and not grow and pk is None and not note:
        errs.append(f"{tag}: 표에 채울 칸이 없습니다")
    if (kinds["free"] or grow or note) and not (isinstance(q.get("a"), str) and q["a"].strip()):
        errs.append(f"{tag}: 자유 칸·줄 더하기·답안 문장이 있는 표는 모범 답안(a)이 있어야 합니다(Claude 채점 기준)")
    if not q.get("e"):
        warns.append(f"{tag}: 해설(e)이 없습니다")
    if q.get("tname") is not None and not (isinstance(q["tname"], str) and q["tname"].strip()):
        errs.append(f"{tag}: tname(표 이름)은 문자열이어야 합니다")
    for c in head + [x for r in rows for x in r]:
        if isinstance(c, str) and re.search(r"<[a-z/]|\$", c, re.I):
            warns.append(f"{tag}: 표 칸 글자에 HTML·수식이 있습니다. 칸은 글자 그대로 비교·전송되니 평문으로 쓰세요: {c[:40]}")
            break
    return errs, warns


# 페이지의 jsWorker와 같은 출력 형식(console.log 인자는 공백으로 잇고, 객체는 JSON)
JS_PRELUDE = r"""const __f=x=>typeof x==='string'?x:x===undefined?'undefined':['function','symbol','bigint'].includes(typeof x)?String(x):(()=>{try{return JSON.stringify(x)}catch(e){return String(x)}})();
console.log=console.info=(...a)=>process.stdout.write(a.map(__f).join(' ')+'\n');
console.warn=console.error=(...a)=>process.stderr.write(a.map(__f).join(' ')+'\n');
const __in=require('fs').readFileSync(0,'utf8').split('\n');let __k=0;globalThis.prompt=()=>__k<__in.length?__in[__k++]:null;
"""


def out_lines(s):
    """페이지의 outLines와 같다: 줄 끝 공백과 마지막 빈 줄은 무시한다."""
    lines = [l.rstrip() for l in s.replace("\r", "").split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    return lines


def run_sol(runner, sol, stdin):
    """모범 코드를 이 컴퓨터에서 실행한다. 실행할 수 없으면 None."""
    if runner == "pyodide":
        # -I는 PYTHON* 환경 변수를 무시하므로 UTF-8 출력은 -X utf8로 맞춘다
        cmd = [sys.executable, "-I", "-X", "utf8", "-c", sol]
    elif runner == "js" and shutil.which("node"):
        fd, path = tempfile.mkstemp(suffix=".js")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(JS_PRELUDE + sol)
        cmd = [shutil.which("node"), path]
    else:
        return None
    p = subprocess.run(cmd, input=stdin or "", capture_output=True, text=True, encoding="utf-8", timeout=20, cwd=tempfile.gettempdir())
    if cmd[-1].endswith(".js"):
        os.remove(cmd[-1])
    return p


def check_runs(d):
    """run.sol을 실행해 run.out을 확인하거나 채운다. 단답형은 정답(ans)과 출력이 같은지도 본다."""
    code = (d.get("profile") or {}).get("code") or {}
    runner = code.get("run")
    errs, n = [], 0
    for q in d["questions"]:
        run = q.get("run")
        if not run:
            continue
        tag, sol = q["id"], run.get("sol")
        if isinstance(sol, str) and sol.strip():
            try:
                p = run_sol(runner, sol, run.get("stdin", ""))
            except subprocess.TimeoutExpired:
                errs.append(f"{tag}: 모범 코드가 20초 안에 끝나지 않습니다")
                continue
            if p is None:
                if "out" not in run:
                    errs.append(f"{tag}: 모범 코드를 이 컴퓨터에서 실행할 수 없어(실행기 {runner}) run.out을 직접 적어야 합니다")
                else:
                    print(f"경고: {tag}: 모범 코드를 실행하지 못해 run.out을 확인하지 않았습니다")
                continue
            if p.returncode != 0:
                errs.append(f"{tag}: 모범 코드가 오류로 끝났습니다:\n{p.stderr.strip()[-600:]}")
                continue
            if "out" not in run:
                run["out"] = p.stdout
            elif out_lines(run["out"]) != out_lines(p.stdout):
                errs.append(f"{tag}: run.out이 모범 코드의 실제 출력과 다릅니다.\n  적은 것: {run['out']!r}\n  실제: {p.stdout!r}")
                continue
            n += 1
        if q.get("t") == "short" and "out" in run:
            keys = q["ans"] if isinstance(q.get("ans"), list) else [q.get("ans", "")]
            if not any(out_lines(k) == out_lines(run["out"]) for k in keys):
                errs.append(f"{tag}: 단답형 정답 {keys}가 코드의 실제 출력 {run['out']!r}과 다릅니다")
        if "out" not in run:
            errs.append(f"{tag}: run.out(의도한 출력)이 없습니다")
    return errs, n


MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml"}


def embed_figs(d, base):
    """fig.src가 로컬 파일이면 data URI로 바꿔 페이지 안에 넣는다 (외부 링크는 끊기거나 막힐 수 있음)."""
    import base64
    total = 0
    for q in d["questions"]:
        f = q.get("fig")
        if not f or not f.get("src") or f["src"].startswith("data:"):
            continue
        if re.match(r"https?://", f["src"]):
            sys.exit(f"{q['id']}: 외부 이미지 주소는 쓰지 않습니다. 파일로 받아 두고 로컬 경로를 적으세요")
        path = os.path.join(base, f["src"])
        ext = os.path.splitext(path)[1].lower()
        if ext not in MIME:
            sys.exit(f"{q['id']}: 지원하지 않는 이미지 형식 {ext}")
        raw = open(path, "rb").read()
        total += len(raw)
        if len(raw) > 400_000:
            print(f"경고: {q['id']} 그림이 {len(raw) // 1000}KB입니다. 줄이면 페이지가 가벼워집니다")
        f["src"] = f"data:{MIME[ext]};base64," + base64.b64encode(raw).decode()
    if total > 8_000_000:
        sys.exit(f"그림이 모두 {total // 1_000_000}MB라 페이지 한도(16MB)에 가깝습니다. 그림을 줄이세요")


def check_js(page, pylib):
    if pylib:
        sys.path.insert(0, pylib)
    try:
        import esprima
    except ImportError:
        print("문법 검사 건너뜀: esprima가 없습니다 (pip install --target <폴더> esprima 후 --pylib로 지정)")
        return True
    ok = True
    for i, js in enumerate(re.findall(r"<script>(.*?)</script>", page, re.S)):
        try:
            esprima.parseScript(js, {"tolerant": False})
        except Exception as e:
            print(f"스크립트 {i} 문법 오류: {e}")
            ok = False
    if ok:
        print("스크립트 문법 OK")
    return ok


def main():
    args = sys.argv[1:]
    pylib = None
    if "--pylib" in args:
        k = args.index("--pylib")
        pylib = args[k + 1]
        del args[k:k + 2]
    no_run = "--no-run" in args
    args = [a for a in args if a != "--no-run"]
    if len(args) != 2:
        print(__doc__)
        sys.exit(2)
    src, out = args
    d = json.load(open(src, encoding="utf-8"))
    errs, warns = validate(d)
    for w in warns:
        print("경고:", w)
    if errs:
        for e in errs:
            print("오류:", e)
        sys.exit(1)
    if any(q.get("run") for q in d["questions"]):
        if no_run:
            print("경고: --no-run이라 코드 문제의 출력을 확인하지 않았습니다")
            missing = [q["id"] for q in d["questions"] if q.get("run") and "out" not in q["run"]]
            if missing:
                sys.exit(f"오류: run.out이 없는 문제가 있습니다(--no-run이면 직접 적어야 함): {missing}")
        else:
            run_errs, n = check_runs(d)
            for e in run_errs:
                print("오류:", e)
            if run_errs:
                sys.exit(1)
            print(f"코드 출력 확인: 모범 코드 {n}개 실행")
    embed_figs(d, os.path.dirname(os.path.abspath(src)))
    tpl = open(TEMPLATE, encoding="utf-8").read()
    data = json.dumps(d, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    page = tpl.replace("@@TITLE@@", html.escape(d["title"])).replace("/*@@DATA@@*/null", data)
    if d.get("lede"):
        page = re.sub(r'<p class="lede">.*?</p>', lambda m: f'<p class="lede">{d["lede"]}</p>', page, count=1, flags=re.S)
    ok = check_js(page, pylib)
    open(out, "w", encoding="utf-8").write(page)
    n = len(d["questions"])
    print(f"작성: {out} ({len(page):,}자) · 단원 {len(d['units'])} · 개념 {len(d['concepts'])} · 문제 {n} "
          f"(객관식 {sum(q['t'] == 'mc' for q in d['questions'])}, 단답형 {sum(q['t'] == 'short' for q in d['questions'])}, "
          f"서술형 {sum(q['t'] == 'open' for q in d['questions'])}, 표 {sum(q['t'] == 'table' for q in d['questions'])}, 종이 풀이 {sum(q.get('work') == 'photo' for q in d['questions'])})")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
