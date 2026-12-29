# TMPDIR는 git 저장소 밖이어야 한다(안이면 git_top()이 상위 .git을 찾아 루트 판정 테스트가 실패한다. 제품 결함 아님).
import contextlib, fcntl, hashlib, importlib.util, io, json, os, re, shlex, shutil, subprocess, sys, tempfile, time, unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

WL = Path(__file__).resolve().parents[1] / "core" / "wl.py"
INST = Path(__file__).resolve().parents[1] / "tools" / "install_project.py"
MIG = Path(__file__).resolve().parents[1] / "tools" / "migrate_v1_to_v2.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
SAMPLE_V2 = FIXTURES / "sample-v2"  # wl.py로 만든 형식 2 샘플(작업 2개, 가상 내용)
V1_LEDGER = FIXTURES / "sample-events.jsonl"  # 형식 1 원장 샘플(사건 3건). 이전 도구 시험에만 쓴다


def load_wl():
    spec = importlib.util.spec_from_file_location("wl", WL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TEST_HOME = Path(tempfile.mkdtemp())  # WL_HOME for every run: update mode off, so no test starts a background update check
(TEST_HOME / "config.json").write_text('{"update": "off"}')
os.environ["WL_HOME"] = str(TEST_HOME)  # also for installer runs without an explicit env and in-process imports: the installer writes the registry there (2.17.0), never into the real ~/.worklog


TOOL_ENV_NAMES = {name for _, name in load_wl().TOOL_ENV}  # every session variable the core reads (CODEX_THREAD_ID, ANTIGRAVITY_CONVERSATION_ID, ...)


def clean_env():
    """The test process's environment without any tool's session variables, so a run inside Codex, Claude Code, Antigravity or
    pi sees no session of its own."""
    env = {k: v for k, v in os.environ.items() if not k.endswith("SESSION_ID") and k not in TOOL_ENV_NAMES | {"WL_TOOL"}}
    env["WL_HOME"] = str(TEST_HOME)
    return env


def run(root, cmd, payload=None, session="s1", tool="codex", extra=(), env=None):
    env = dict(clean_env(), WL_TOOL=tool, WL_SESSION_ID=session, **(env or {}))
    p = subprocess.run([sys.executable, "-B", str(WL), cmd, *extra, "--root", str(root)], input=json.dumps(payload) if payload else "",
                       capture_output=True, text=True, env=env)
    return p.returncode, p.stdout


def hook(root, cmd, session="s1", tool="claude", env=None, raw=None, extra=(), **event):
    """Hook as the tool runs it: no --root, event JSON on stdin (cwd, session_id, ...)."""
    event = dict({"cwd": str(root), "session_id": session}, **event)
    p = subprocess.run([sys.executable, "-B", str(WL), cmd, "--tool", tool, *extra], input=json.dumps(event) if raw is None else raw,
                       capture_output=True, text=True, env=dict(clean_env(), **(env or {})), cwd=tempfile.gettempdir())
    return p.returncode, p.stdout


def session_file(root, name="claude_s1"):
    return root / ".worklog" / "sessions" / f"{name}.json"


def new_work(root, title="t", session="s1", tool="codex", quote="새 작업", force=True):
    """Fixture setup: each call stands for its own turn, so --force (2.26.0 refuses a second new-work of a session in the same
    turn, turn 0 too). The guard itself is tested with force=False (AutoConnectTest, NewWorkRetryTest)."""
    return run(root, "new-work", session=session, tool=tool, extra=[title, "--quote", quote, *(["--force"] if force else [])])


def use(root, wid="t", session="s1", tool="codex", quote="이어서"):
    return run(root, "use", session=session, tool=tool, extra=[wid, "--quote", quote])


class VersionTest(unittest.TestCase):
    def test_version_matches_changelog(self):
        """`wl.py version` works without a .worklog and its number is the first `## x.y.z` in CHANGELOG.md."""
        with tempfile.TemporaryDirectory() as tmp:
            rc, out = run(Path(tmp), "version")
        self.assertEqual(rc, 0)
        info = json.loads(out)
        changelog = (WL.parents[1] / "CHANGELOG.md").read_text()
        first = re.search(r"^## (\d+\.\d+\.\d+)", changelog, re.M)
        self.assertIsNotNone(first, "CHANGELOG.md needs a `## x.y.z` heading")
        self.assertEqual(info["version"], first.group(1))
        self.assertEqual(info["format"], "worklog/2")
        heads = [tuple(map(int, m.split("."))) for m in re.findall(r"^## (\d+\.\d+\.\d+)", changelog, re.M)]
        for newer, older in zip(heads, heads[1:]):  # 번호 규칙: 바로 앞 항목에서 정확히 한 자리만 오른다(건너뜀 금지)
            x, y, z = older
            self.assertIn(newer, [(x + 1, 0, 0), (x, y + 1, 0), (x, y, z + 1)], f"{older} → {newer}")


class CoreTest(unittest.TestCase):
    """형식 1 시험을 형식 2로 옮긴 것: 작업 하나(`t`)를 new-work로 만든 뒤 같은 동작."""
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.wd = self.root / ".worklog/works/t"

    def start(self, root=None, session="s1", tool="codex"):
        r, out = new_work(root or self.root, "t", session=session, tool=tool)
        self.assertEqual((r, json.loads(out)["id"]), (0, "t"), out)

    def test_scenario(self):
        self.start()
        r, out = run(self.root, "save", {"type": "REQUEST", "summary": "계획", "quote": "7분", "goal": "하루 돌아보기",
                                         "decisions": [{"text": "수요일 저녁 식사 후 종이 노트 7분"}],
                                         "constraints": ["알림 등록 금지", "다른 프로젝트 자료 조회 금지"],
                                         "waiting": ["note-guide.md 다음 요청까지 보류"], "next_action": "대기"})
        self.assertEqual(r, 0, out)
        r, out = run(self.root, "save", {"type": "D_USER", "summary": "11분", "quote": "11분으로",
                                         "decisions": [{"text": "11분", "replaces": "D1"}]})
        self.assertEqual(r, 0, out)
        s = json.loads((self.wd / "state.json").read_text())
        self.assertEqual([d["id"] for d in s["decisions"]], ["D2"])
        self.assertEqual(len(s["constraints"]), 2)  # 제약은 언급 없이도 유지
        (self.root / "note-guide.md").write_text("수요일 저녁 식사 후 종이 노트에\n11분 동안 적는다. 알림은 따로 만들지 않는다.")
        r, out = run(self.root, "save", {"type": "RESULT", "summary": "안내문", "artifacts": [{"path": "note-guide.md"}],
                                         "check": {"D2": "'11분'"}, "waiting": []})
        self.assertEqual(r, 2)
        self.assertIn("C1", out)  # 누락 제약 지목
        self.assertEqual(len((self.wd / "events.jsonl").read_text().splitlines()), 2)  # 거부 시 미저장
        r, out = run(self.root, "save", {"type": "RESULT", "summary": "안내문", "artifacts": [{"path": "note-guide.md"}],
                                         "check": {"D2": "'노트에 11분 동안'", "C1": "본문: '알림은 따로 만들지 않는다'",
                                                   "C2": "미반영: 자료 조회를 하지 않았고 본문에 넣을 내용이 아님"},
                                         "waiting": []})
        self.assertEqual(r, 0, out)
        r, out = run(self.root, "verify")
        self.assertEqual(r, 0, out)

    def test_goal_once_and_quote(self):
        self.start()
        self.assertEqual(run(self.root, "save", {"type": "REQUEST", "summary": "x"})[0], 2)  # quote 없음
        self.assertEqual(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "goal": "g"})[0], 0)
        self.assertEqual(run(self.root, "save", {"type": "D_USER", "summary": "x", "quote": "q", "goal": "g2"})[0], 2)

    def test_writer(self):  # 세션 독점 없음: 다른 세션도 show 후 저장. takeover는 선택 기록
        self.start(session="a")
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}, session="a")
        use(self.root, session="b", tool="claude")
        run(self.root, "show", session="b", tool="claude")
        r, out = run(self.root, "save", {"type": "CHECKPOINT", "summary": "y"}, session="b", tool="claude")
        self.assertEqual(r, 0, out)
        self.assertEqual(json.loads((self.wd / "writer.json").read_text()),
                         {"tool": "claude", "session_id": "b", "seq": 2})
        run(self.root, "show", session="a")
        r, out = run(self.root, "save", {"type": "WRITER_ACQUIRED", "summary": "인수", "takeover": "사용자 승인",
                                         "quote": "코덱스가 이어서 해"}, session="a")
        self.assertEqual(r, 0, out)
        ev = json.loads((self.wd / "events.jsonl").read_text().splitlines()[-1])
        self.assertEqual(ev["writer_acquired"]["from"]["session_id"], "b")

    def test_stale_projection_rebuilt(self):
        self.start()
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "constraints": ["c"]})
        (self.wd / "state.json").write_text("{}")
        self.assertEqual(run(self.root, "verify")[0], 1)
        r, out = run(self.root, "show")
        self.assertIn("다시 만들었다", out)
        self.assertEqual(run(self.root, "verify")[0], 0)

    def test_tampered_chain(self):
        self.start()
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"})
        run(self.root, "save", {"type": "CHECKPOINT", "summary": "y"})
        p = self.wd / "events.jsonl"
        lines = p.read_text().splitlines()
        p.write_text(lines[0].replace('"x"', '"X"') + "\n" + lines[1] + "\n")
        r, out = run(self.root, "show")
        self.assertEqual(r, 2)

    def test_duplicates_ignored_and_removal_rule(self):
        self.start()
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "constraints": ["알림 금지"],
                                "decisions": [{"text": "11분"}]})
        r, out = run(self.root, "save", {"type": "CHANGE", "summary": "y", "constraints": [" 알림  금지", "게시 금지"],
                                         "decisions": [{"text": "11분"}]})
        self.assertEqual(r, 0, out)
        self.assertEqual(len(json.loads(out)["ignored_duplicates"]), 2)
        s = json.loads((self.wd / "state.json").read_text())
        self.assertEqual([c["id"] for c in s["constraints"]], ["C1", "C2"])
        self.assertEqual(len(s["decisions"]), 1)
        r, out = run(self.root, "save", {"type": "RESULT", "summary": "z", "quote": "대조해", "constraints_remove": {"C1": "중복"}})
        self.assertEqual(r, 2)
        r, out = run(self.root, "save", {"type": "D_USER", "summary": "z", "quote": "알림 금지는 풀어", "constraints_remove": {"C1": "사용자 해제"}})
        self.assertEqual(r, 0, out)

    def test_refs_and_import_fields(self):
        self.start()
        self.assertEqual(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "refs": ["B03"]})[0], 2)
        r, out = run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "refs": [{"kind": "block", "id": "B03"}],
                                         "occurred_at": "2026-08-11T13:54:43Z", "source": {"path": "a.jsonl", "line": 1}})
        self.assertEqual(r, 0, out)
        ev = json.loads((self.wd / "events.jsonl").read_text())
        self.assertEqual(ev["occurred_at"], "2026-08-11T13:54:43Z")
        self.assertEqual(ev["refs"][0]["id"], "B03")

    def test_hook_output(self):
        r, out = run(self.root, "hook")  # 미연결 폴더: NOT_CONNECTED 한 줄(2.21.0)
        self.assertEqual(r, 0)
        self.assertIn("| NOT_CONNECTED |", json.loads(out)["hookSpecificOutput"]["additionalContext"])
        self.start()
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "constraints": ["게시 금지"]})
        ctx = json.loads(run(self.root, "hook")[1])["hookSpecificOutput"]
        self.assertEqual(ctx["hookEventName"], "SessionStart")
        self.assertIn("C1: 게시 금지", ctx["additionalContext"])

    def test_sample_v2_folds(self):  # 저장된 형식 2 원장 사본(tests/fixtures/sample-v2, 작업 2개)이 그대로 읽힌다
        shutil.copytree(SAMPLE_V2 / ".worklog", self.root / ".worklog")
        r, out = run(self.root, "verify", extra=["--all"])
        self.assertEqual(r, 0, out)
        self.assertEqual([(w["work"], w["events"], w["status"]) for w in json.loads(out)["works"]],
                         [("garden-plan", 2, "ACTIVE"), ("reading-log", 3, "PAUSED")])
        self.assertIn("NO_CURRENT_WORK", json.loads(run(self.root, "hook")[1])["hookSpecificOutput"]["additionalContext"])
        garden = (self.root / ".worklog/works/garden-plan/events.jsonl").read_bytes()
        out = use(self.root, "reading-log", quote="reading-log 이어서")[1]
        self.assertIn("D2: Log for 15 minutes after dinner (대체: D1)", out)
        self.assertIn("C2: Keep the guide under one page", out)
        self.assertIn("상태: PAUSED", out)
        r, out = run(self.root, "save", {"type": "CHECKPOINT", "summary": "y"})
        self.assertEqual((r, json.loads(out)["seq"]), (0, 4), out)
        self.assertEqual((self.root / ".worklog/works/garden-plan/events.jsonl").read_bytes(), garden)  # 다른 작업 불변
        self.assertEqual(run(self.root, "verify", extra=["--all"])[0], 0)

    def test_concurrent_tools_single_writer(self):
        import concurrent.futures as cf
        self.start()
        jobs = [("codex", f"c{i}") for i in range(4)] + [("claude", f"k{i}") for i in range(4)]
        def go(t):  # work 필드로 작업을 명시한 저장
            return run(self.root, "save", {"work": "t", "type": "REQUEST", "summary": t[1], "quote": "q"}, session=t[1], tool=t[0])[0]
        with cf.ThreadPoolExecutor(8) as ex:
            codes = list(ex.map(go, jobs))
        self.assertEqual(codes.count(0), 1)  # 잠금으로 직렬화: 첫 저장만 성공, 나머지는 기록을 읽지 않아 거부
        self.assertEqual(run(self.root, "verify")[0], 0)

    def test_save_rejects_same_session_repeat(self):
        """같은 세션이 직전 사건과 같은 type·summary로 다시 저장하면 거부(되감기 뒤 재저장). 다른 세션이나 다른 summary는 허용."""
        self.start(session="a")
        self.assertEqual(run(self.root, "save", {"type": "CHECKPOINT", "summary": "결정 2 저장"}, session="a")[0], 0)
        r, out = run(self.root, "save", {"type": "CHECKPOINT", "summary": " 결정 2  저장 "}, session="a")  # 공백 차이는 같은 글자
        self.assertEqual(r, 2, out)
        self.assertIn("직전 사건 E0001와 같은 세션·같은 summary", json.loads(out)["error"])
        self.assertIn("skip", json.loads(out)["error"])
        self.assertEqual(run(self.root, "save", {"type": "RESULT", "summary": "결정 2 저장"}, session="a")[0], 0)  # type이 다르면 허용
        self.assertEqual(run(self.root, "save", {"type": "RESULT", "summary": "결정 3 저장"}, session="a")[0], 0)
        r, out = use(self.root, session="b", tool="claude")
        self.assertEqual(r, 0, out)
        self.assertEqual(run(self.root, "save", {"type": "RESULT", "summary": "결정 3 저장"}, session="b", tool="claude")[0], 0)  # 다른 세션은 허용
        self.assertEqual(len((self.wd / "events.jsonl").read_text().splitlines()), 4)

    def test_worktree_warning(self):
        """루트의 .git이 파일(git worktree)이면 SessionStart 주입·save·skip·verify·use에 경고, 폴더면 없음."""
        self.start()
        (self.root / ".git").mkdir()
        r, out = hook(self.root, "hook")
        self.assertNotIn("worktree", out)
        self.assertNotIn("warning_worktree", run(self.root, "skip", extra=["읽기 전용"])[1])
        (self.root / ".git").rmdir()
        (self.root / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\n")
        r, out = hook(self.root, "hook")
        self.assertEqual(r, 0, out)
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[Worklog worktree 경고] git worktree 안입니다", ctx.split("## ")[0])  # head(주입 본문 앞)에 붙는다
        r, out = run(self.root, "save", {"type": "CHECKPOINT", "summary": "w"})
        self.assertEqual(r, 0, out)
        self.assertIn("events.jsonl이 충돌", json.loads(out)["warning_worktree"])
        self.assertIn("warning_worktree", run(self.root, "skip", extra=["읽기 전용"])[1])
        self.assertIn("warning_worktree", json.loads(run(self.root, "verify", extra=["--all"])[1])["hooks"])
        self.assertIn("[Worklog worktree 경고]", use(self.root, session="b", tool="pi")[1])
        self.assertIn("warning_worktree", run(self.root, "skip", session="b", tool="pi", extra=["읽기 전용"])[1])

    def test_artifacts_missing_same_session_only(self):
        """이 세션이 기록한 산출물의 파일이 없으면 show·use·주입·save·skip에 표시. 다른 세션에는 없음. state.md에는 안 들어감.
        2.27.0 (U12 A): 같은 path(Eid)는 세션당 한 번만 보인다 — 경로마다 처음 보는 출력 하나에만 나온다."""
        self.start(session="a")
        names = ("a.md", "k.md", "v.md", "h.md")
        for n in names:
            (self.root / n).write_text("본문 한 줄 " + n)
        r, out = run(self.root, "save", {"type": "RESULT", "summary": "s", "artifacts": [{"path": n} for n in names]}, session="a")
        self.assertEqual(r, 0, out)
        self.assertNotIn("artifacts_missing", out)
        (self.root / "a.md").unlink()
        self.assertIn("[Worklog 산출물 없음] 이 세션이 기록한 산출물이 실제 파일에 없다: a.md(E0001)", run(self.root, "show", session="a")[1])
        (self.root / "k.md").unlink()
        self.assertEqual(json.loads(run(self.root, "skip", session="a", extra=["읽기 전용"])[1])["artifacts_missing"], ["k.md(E0001)"])
        (self.root / "v.md").unlink()
        out = json.loads(run(self.root, "save", {"type": "CHECKPOINT", "summary": "c"}, session="a")[1])
        self.assertEqual(out["artifacts_missing"], ["v.md(E0001)"])
        (self.root / "h.md").unlink()
        ctx = json.loads(hook(self.root, "hook", session="a", tool="codex")[1])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[Worklog 산출물 없음] 이 세션이 기록한 산출물이 실제 파일에 없다: h.md(E0001).", ctx)
        self.assertNotIn("산출물 없음", run(self.root, "show", session="a")[1])          # 이미 알린 것은 다시 보이지 않는다
        self.assertNotIn("artifacts_missing", run(self.root, "skip", session="a", extra=["읽기 전용"])[1])
        self.assertNotIn("산출물 없음", (self.wd / "state.md").read_text())  # 출력에만 붙고 투영에는 없다
        self.assertTrue(json.loads(run(self.root, "verify", extra=["--all"], session="a")[1])["ok"])
        r, out = use(self.root, session="b", tool="claude")
        self.assertEqual(r, 0, out)
        self.assertNotIn("산출물 없음", out)  # 다른 세션이 기록한 산출물은 잔소리하지 않는다
        self.assertNotIn("artifacts_missing", run(self.root, "skip", session="b", tool="claude", extra=["읽기 전용"])[1])
        (self.root / "a.md").write_text("복구")
        self.assertNotIn("산출물 없음", run(self.root, "show", session="a")[1])

    def test_verify_artifacts(self):
        """verify는 모든 산출물의 존재·해시를 대조해 artifacts에 보고하고 ok에는 반영하지 않는다."""
        self.start()
        for n in ("x.md", "y.md", "z.md"):
            (self.root / n).write_text(n)
        r, out = run(self.root, "save", {"type": "RESULT", "summary": "s", "artifacts": [{"path": n} for n in ("x.md", "y.md", "z.md")]})
        self.assertEqual(r, 0, out)
        (self.root / "x.md").unlink()
        (self.root / "y.md").write_text("바뀜")
        r, out = run(self.root, "verify", extra=["--all"])
        self.assertEqual(r, 0, out)
        self.assertEqual(json.loads(out)["works"][0]["artifacts"], {"missing": ["x.md(E0001)"], "changed": 1, "checked": 3})
        self.assertEqual(json.loads(run(self.root, "verify", extra=["--work", "t"])[1])["artifacts"]["missing"], ["x.md(E0001)"])

    def test_freshness(self):
        self.start(session="a")
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}, session="a")
        r, out = run(self.root, "save", {"work": "t", "type": "CHECKPOINT", "summary": "y"}, session="b", tool="claude")
        self.assertEqual(r, 2)  # 읽지 않은 세션
        self.assertIn("show 먼저", out)
        r, out = use(self.root, session="b", tool="claude")  # use는 현황을 보여 주고 읽은 것으로 친다
        self.assertEqual(r, 0, out)
        self.assertIn("(seq 1,", out)
        self.assertEqual(run(self.root, "save", {"type": "CHECKPOINT", "summary": "a2"}, session="a")[0], 0)  # seq 2
        r, out = run(self.root, "save", {"type": "CHECKPOINT", "summary": "y"}, session="b", tool="claude")
        self.assertEqual(r, 2)
        self.assertIn("기록이 바뀌었습니다(seq 1→2)", out)
        self.assertEqual(len((self.wd / "events.jsonl").read_text().splitlines()), 2)
        run(self.root, "show", session="b", tool="claude")
        r, out = run(self.root, "save", {"type": "CHECKPOINT", "summary": "y"}, session="b", tool="claude")
        self.assertEqual(r, 0, out)
        use(self.root, session="c", tool="claude")  # c는 seq 3까지 읽음
        self.assertEqual(run(self.root, "save", {"type": "CHECKPOINT", "summary": "a4"}, session="a")[0], 2)  # a는 seq 2까지
        run(self.root, "show", session="a")
        self.assertEqual(run(self.root, "save", {"type": "CHECKPOINT", "summary": "a4"}, session="a")[0], 0)  # seq 4
        self.assertEqual(run(self.root, "save", {"type": "CHECKPOINT", "summary": "z"}, session="c", tool="claude")[0], 2)
        hook(self.root, "hook", session="c")  # SessionStart도 현재 작업을 읽은 것으로 친다
        self.assertEqual(run(self.root, "save", {"type": "CHECKPOINT", "summary": "z"}, session="c", tool="claude")[0], 0)
        self.assertEqual(run(self.root, "verify", extra=["--work", "t"])[0], 0)

    def test_check_quotes(self):
        self.start()
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "decisions": [{"text": "11분"}],
                                "constraints": ["알림 금지"]})
        (self.root / "a.md").write_text("저녁 식사 후\n  11분   동안 적는다.")
        (self.root / "b.md").write_text("알림은 만들지 않는다.")
        arts = [{"path": "a.md"}, {"path": "b.md"}]
        r, out = run(self.root, "save", {"type": "RESULT", "summary": "s", "artifacts": arts,
                                         "check": {"D1": "본문 인용 '7분 동안'", "C1": "'알림은 만들지 않는다'"}})
        self.assertEqual(r, 2)
        self.assertIn("check D1의 인용이 산출물에 없습니다: '7분 동안'", json.loads(out)["error"])
        r, out = run(self.root, "save", {"type": "RESULT", "summary": "s", "artifacts": arts,
                                         "check": {"D1": "11분으로 반영함", "C1": "미반영: 알림은 만들지 않음"}})
        self.assertEqual(r, 2)  # 인용 없으면 값 전체를 대조
        r, out = run(self.root, "save", {"type": "RESULT", "summary": "s", "artifacts": arts,
                                         "check": {"D1": 'D1 반영: "식사 후 11분 동안"', "C1": "미반영: 알림은 만들지 않음"}})
        self.assertEqual(r, 0, out)  # 공백 정규화, 큰따옴표
        self.assertEqual(json.loads(out)["unreflected"], ["C1"])
        r, out = run(self.root, "save", {"type": "RESULT", "summary": "s2", "artifacts": arts,
                                         "check": {"D1": "'11분 동안'", "C1": "'알림은 만들지 않는다'"}})
        self.assertEqual(r, 0, out)  # 두 번째 산출물에만 있는 인용도 통과
        self.assertEqual(json.loads(out)["unreflected"], [])

    def test_stop_hook_turns(self):
        self.start(tool="claude")
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}, tool="claude")
        self.assertEqual(hook(self.root, "turn-start"), (0, ""))
        r, out = hook(self.root, "stop-hook")
        self.assertEqual(r, 0)
        block = json.loads(out)
        self.assertEqual(block["decision"], "block")
        self.assertIn("skip", block["reason"])
        self.assertEqual(hook(self.root, "stop-hook", stop_hook_active=True), (0, ""))  # 반복 방지
        self.assertEqual(run(self.root, "save", {"type": "CHECKPOINT", "summary": "y"}, tool="claude")[0], 0)
        self.assertEqual(hook(self.root, "stop-hook"), (0, ""))
        hook(self.root, "turn-start")
        self.assertEqual(json.loads(hook(self.root, "stop-hook")[1])["decision"], "block")
        self.assertEqual(run(self.root, "skip", tool="claude")[0], 2)  # 이유 필수
        r, out = run(self.root, "skip", tool="claude", extra=["읽기 전용: 질문에 답만 함"])
        self.assertEqual((r, json.loads(out)), (0, {"ok": True, "turn": 4,  # 통과한 Stop 2회가 턴을 넘겼다(2.16.0). 이 세션에서 돈 Hook: turn-start·stop-hook
                                                    "hooks": {"session_start": False, "turn_start": True, "stop": True}}))
        self.assertEqual(hook(self.root, "stop-hook"), (0, ""))
        self.assertEqual(len((self.wd / "events.jsonl").read_text().splitlines()), 2)  # skip은 원장에 안 씀
        self.assertEqual(json.loads(hook(self.root, "stop-hook", session="other")[1] or "{}"), {})  # 턴 시작 없는 세션은 통과

    def test_hooks_silent_without_worklog(self):
        """2.21.0: SessionStart says NOT_CONNECTED in one line (root = the event's cwd); turn-start·stop-hook stay silent.
        2.25.0: the header also carries auto= and git=; with auto=on the line says to connect on the first request worth recording."""
        r, out = hook(self.root, "hook")
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertEqual((r, ctx.count("\n")), (0, 1))
        self.assertTrue(ctx.startswith(f"[Worklog worklog/2 SessionStart | NOT_CONNECTED | root={self.root.resolve()} | auto=on | git=no] "), ctx)
        self.assertIn(f'new-work "<제목>" --quote "<요청 원문>" --root {self.root.resolve()}', ctx)
        for cmd in ("turn-start", "stop-hook"):
            self.assertEqual(hook(self.root, cmd), (0, ""), cmd)
        self.assertFalse((self.root / ".worklog").exists())

    # --- 회귀 시험 ---
    def test_fix1_session_updates_locked(self):
        import concurrent.futures as cf
        self.start(tool="claude")
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}, tool="claude")
        jobs = ["turn-start"] * 12 + ["hook"] * 6
        with cf.ThreadPoolExecutor(18) as ex:
            codes = [r for r, _ in ex.map(lambda c: hook(self.root, c), jobs)]
        self.assertEqual(codes, [0] * 18)
        s = json.loads(session_file(self.root).read_text())
        self.assertEqual((s["turn"], s["last_seen"], s["current_work"]), (12, {"t": 1}, "t"))  # 갱신 손실 없음
        self.assertEqual(list(self.root.glob(".worklog/**/*.tmp")), [])  # 고유 임시 파일, 남김 없음

    def test_fix2_show_rereads_under_lock(self):
        self.start()
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"})
        run(self.root, "save", {"type": "CHECKPOINT", "summary": "y"})
        ledger = self.wd / "events.jsonl"
        full = ledger.read_bytes()
        ledger.write_bytes(full.splitlines(keepends=True)[0])  # show가 볼 seq 1
        (self.wd / "state.json").write_text("{}")  # 복구 필요
        with open(self.root / ".worklog/.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            env = dict(clean_env(), WL_TOOL="codex", WL_SESSION_ID="s1")
            p = subprocess.Popen([sys.executable, "-B", str(WL), "show", "--root", str(self.root)],
                                 stdout=subprocess.PIPE, text=True, env=env)
            time.sleep(0.5)
            ledger.write_bytes(full)  # 잠금 중 다른 save가 seq 2를 추가한 상황
        out, _ = p.communicate(timeout=30)
        self.assertIn("seq 2", out)
        self.assertEqual(json.loads((self.wd / "state.json").read_text())["seq"], 2)
        self.assertEqual(run(self.root, "verify")[0], 0)

    def test_fix3_artifact_read_once(self):
        self.start()
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "decisions": [{"text": "11분"}]})
        art = self.root / "a.md"
        art.write_text("7분 동안 적는다.")
        real, reads = Path.read_bytes, []
        def fake(path):  # 두 번째 읽기부터 내용이 바뀌는 산출물
            if path.name != "a.md":
                return real(path)
            reads.append(1)
            return "7분 동안 적는다.".encode() if len(reads) == 1 else "11분 동안 적는다.".encode()
        wl = load_wl()
        payload = {"type": "RESULT", "summary": "s", "artifacts": [{"path": "a.md"}], "check": {"D1": "'11분 동안 적는다'"}}
        with mock.patch.object(Path, "read_bytes", fake), mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(wl.Reject) as cm:
                wl.cmd_save(Namespace(root=str(self.root), tool="codex", session="s1"))
        self.assertIn("인용이 산출물에 없습니다", str(cm.exception))
        self.assertEqual(len(reads), 1)

    def test_fix4_corrupt_session_file(self):
        self.start(tool="claude")
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}, tool="claude")
        hook(self.root, "turn-start")
        for bad in ("{broken", "[]", '{"turn": "2"}', '{"turn": true}'):
            session_file(self.root).write_text(bad)
            r, out = hook(self.root, "stop-hook")
            self.assertEqual(r, 0, bad)
            self.assertEqual(json.loads(out)["decision"], "block", bad)
            self.assertIn("세션 파일을 읽을 수 없습니다", json.loads(out)["reason"])
            self.assertEqual(hook(self.root, "stop-hook", stop_hook_active=True), (0, ""))
        r, out = run(self.root, "skip", tool="claude", extra=["읽기 전용"])  # skip이 새로 만든다
        self.assertEqual(r, 0, out)
        self.assertEqual(hook(self.root, "stop-hook"), (0, ""))
        session_file(self.root).write_text("{broken")
        r, out = run(self.root, "save", {"type": "CHECKPOINT", "summary": "y"}, tool="claude")
        self.assertEqual(r, 2)  # 현재 작업도 잃었으므로 작업 지정 요구
        self.assertIn("현재 작업이 없습니다", out)
        r, out = run(self.root, "save", {"work": "t", "type": "CHECKPOINT", "summary": "y"}, tool="claude")
        self.assertEqual(r, 2)  # 무엇을 읽었는지 모르므로 show 먼저
        self.assertIn("show 먼저", out)
        session_file(self.root).write_text("{broken")
        self.assertEqual(hook(self.root, "turn-start"), (0, ""))  # 예외 없이 새로 만든다
        self.assertEqual(json.loads(session_file(self.root).read_text())["turn"], 1)
        use(self.root, tool="claude")
        run(self.root, "show", tool="claude")
        self.assertEqual(run(self.root, "save", {"type": "CHECKPOINT", "summary": "y"}, tool="claude")[0], 0)
        self.assertEqual(hook(self.root, "stop-hook"), (0, ""))

    def test_fix5_sessionstart_without_session_id(self):
        self.start()
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "constraints": ["게시 금지"],
                                "next_action": "게시 전 검토"})
        r, out = hook(self.root, "hook", raw=json.dumps({"cwd": str(self.root)}))
        self.assertEqual(r, 0)
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("| NO_CURRENT_WORK |", ctx)  # 세션을 모르면 현재 작업도 없다: 목록만
        self.assertIn("- t · t · ACTIVE · ", ctx)
        self.assertIn("다음: 게시 전 검토", ctx)
        self.assertEqual([p.name for p in (self.root / ".worklog/sessions").iterdir()], ["codex_s1.json"])  # 새 세션 파일 없음
        for cmd in ("turn-start", "stop-hook"):
            self.assertEqual(hook(self.root, cmd, raw=json.dumps({"cwd": str(self.root)})), (0, ""))

    def test_fix6_7_check_reason_and_quotes(self):
        self.start()
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "decisions": [{"text": "11분"}],
                                "constraints": ["알림 금지"]})
        (self.root / "a.md").write_text("저녁 식사 후\n11분 동안 적는다. 알림은 만들지 않는다.")
        def save(d1, c1):
            return run(self.root, "save", {"type": "RESULT", "summary": "s", "artifacts": [{"path": "a.md"}],
                                           "check": {"D1": d1, "C1": c1}})
        r, out = save("'11분 동안 적는다'", "미반영:   ")
        self.assertEqual(r, 2)
        self.assertIn("C1의 미반영 이유가 비어", out)
        r, out = save("'11분'", "'알림은 만들지'")
        self.assertEqual(r, 2)
        self.assertIn("D1의 인용이 너무 짧습니다(4자 이상)", out)
        r, out = save("본문: '저녁 식사 후\n  11분 동안'", "미반영: 알림 등록 안내는 범위 밖")  # 여러 줄 인용
        self.assertEqual(r, 0, out)
        self.assertEqual(json.loads(out)["unreflected"], ["C1"])

    def test_fix8_tool_picks_its_native_env(self):
        self.start()
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"})
        env = {"CODEX_THREAD_ID": "outer", "CLAUDE_CODE_SESSION_ID": "inner"}
        hook(self.root, "turn-start", raw="{}", extra=["--root", str(self.root)], env=env)
        self.assertEqual(json.loads(session_file(self.root, "claude_inner").read_text())["turn"], 1)
        self.assertFalse(session_file(self.root, "codex_outer").exists())
        r, out = hook(self.root, "skip", raw="", extra=["이유", "--root", str(self.root)], env=env)
        self.assertEqual((r, json.loads(out)["turn"]), (0, 1))

    def test_fix9_bad_stdin(self):
        self.start(tool="claude")
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}, tool="claude")
        for raw in ("[1]", "not json", json.dumps({"cwd": 123, "session_id": 5})):
            for cmd in ("hook", "turn-start", "stop-hook"):
                r, out = hook(self.root, cmd, raw=raw, extra=["--root", str(self.root)])
                self.assertEqual(r, 0, (raw, cmd))
        hook(self.root, "turn-start")
        r, out = hook(self.root, "stop-hook", stop_hook_active="false")  # 문자열은 참이 아님
        self.assertEqual(json.loads(out)["decision"], "block")

    def test_fix10_worklog_dir_is_connection(self):
        (self.root / ".worklog").mkdir()
        r, out = hook(self.root, "hook")
        self.assertIn("[Worklog worklog/2 SessionStart | EMPTY |", json.loads(out)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(hook(self.root, "turn-start"), (0, ""))
        self.assertEqual(json.loads(session_file(self.root).read_text())["turn"], 1)
        self.assertEqual(json.loads(hook(self.root, "stop-hook")[1])["decision"], "block")
        self.assertEqual(run(self.root, "skip", tool="claude", extra=["읽기 전용"])[0], 0)
        self.assertEqual(hook(self.root, "stop-hook"), (0, ""))
        hook(self.root, "turn-start")
        self.start(session="new", tool="claude")
        r, out = run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}, session="new", tool="claude")
        self.assertEqual(r, 0, out)  # 원장이 없으면 show 먼저 규칙 없음
        self.assertTrue((self.wd / "events.jsonl").exists())

    def test_installer_claude(self):
        inst = Path(__file__).resolve().parents[1] / "tools" / "install_project.py"
        (self.root / "CLAUDE.md").write_text("# 기존 내용\n")
        for _ in range(2):  # 두 번 실행해도 블록은 하나
            subprocess.run([sys.executable, "-B", str(inst), "--tool", "claude", "--root", str(self.root)], check=True, capture_output=True)
        text = (self.root / "CLAUDE.md").read_text()
        self.assertTrue(text.startswith("# 기존 내용"))
        self.assertEqual(text.count("worklog-shared:begin"), 1)
        hooks = json.loads((self.root / ".claude/settings.local.json").read_text())["hooks"]["SessionStart"]
        self.assertEqual(len(hooks), 1)
        cmd = hooks[0]["hooks"][0]["command"]
        r, out = run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}, session="x", tool="claude")
        self.assertEqual(r, 2)  # 설치 직후에는 작업이 없어 저장이 거부된다
        self.assertIn("현재 작업이 없습니다", json.loads(out)["error"])
        self.start(session="x", tool="claude")
        r, out = run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "constraints": ["게시 금지"]},
                     session="x", tool="claude")
        self.assertEqual(r, 0, out)
        p = subprocess.run(cmd, shell=True, input=json.dumps({"cwd": str(self.root), "source": "compact", "session_id": "x"}),
                           capture_output=True, text=True)
        out = json.loads(p.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "SessionStart")
        self.assertIn("| PROVIDED |", out["additionalContext"])  # 설치된 Hook이 기록 있는 현재 작업을 주입
        self.assertIn("C1: 게시 금지", out["additionalContext"])
        skill = (self.root / ".claude/skills/worklog/SKILL.md").read_text()
        self.assertTrue(skill.endswith("규칙은 CLAUDE.md/AGENTS.md(agy는 rules/worklog.md)의 Worklog 블록을 따른다.\n"))  # 2.29.0 U25
        self.assertNotIn("save 입력 형식", skill)                                                 # 규칙 사본 없음
        manifest = json.loads((self.root / ".worklog/install.json").read_text())["claude"]  # 2단계: 설치 원본 해시 기록
        self.assertEqual(manifest["rules_src_sha"], hashlib.sha256((inst.parents[1] / "adapters/rules.md").read_bytes()).hexdigest())
        self.assertEqual(manifest["version"], json.loads(run(self.root, "version")[1])["version"])
        self.assertNotIn("warning_install", json.loads(run(self.root, "skip", extra=("x",), session="x", tool="claude")[1]))
        backups = list(self.root.glob("CLAUDE.md.bak-worklog-*"))
        self.assertEqual(len(backups), 1)  # 날짜·시각 붙은 백업, 두 번째 실행은 변경 없음
        self.assertEqual(backups[0].read_text(), "# 기존 내용\n")

    def test_installer_gitignore_in_git_project(self):
        """2.18.0: git 프로젝트면 .gitignore에 `.worklog/`를 더하고(2.11.0~2.17.x의 sessions/·.lock 줄은 치움), 이미 무시 중이거나 git 아닌 폴더는 건드리지 않는다."""
        inst = INST
        run_inst = lambda: subprocess.run([sys.executable, "-B", str(inst), "--tool", "claude", "--root", str(self.root)], check=True, capture_output=True)
        run_inst()
        self.assertFalse((self.root / ".gitignore").exists())  # git 저장소가 아니면 만들지 않는다
        (self.root / ".git").mkdir()
        (self.root / ".gitignore").write_text("node_modules/\n.worklog/.lock\n.worklog/sessions/\n")  # 옛 설치본
        run_inst()
        text = (self.root / ".gitignore").read_text()
        self.assertEqual(text, "node_modules/\n.worklog/\n")  # 옛 두 줄은 빠지고 전체 무시 한 줄
        self.assertEqual(len(list(self.root.glob(".gitignore.bak-worklog-*"))), 1)  # 기존 파일은 백업
        run_inst()
        self.assertEqual((self.root / ".gitignore").read_text(), text)  # 두 번째 실행은 변경 없음
        self.assertEqual(len(list(self.root.glob(".gitignore.bak-worklog-*"))), 1)
        subprocess.run([sys.executable, "-B", str(inst), "--tool", "claude", "--root", str(self.root), "--no-worklog-dir"], check=True, capture_output=True)
        self.assertEqual((self.root / ".gitignore").read_text(), text)  # 상위 폴더 설치는 .gitignore를 건드리지 않는다
        (self.root / ".gitignore").write_text("/.worklog\n")  # 사용자가 이미 다른 표기로 무시 중
        run_inst()
        self.assertEqual((self.root / ".gitignore").read_text(), "/.worklog\n")
        (self.root / ".gitignore").unlink()
        run_inst()
        self.assertEqual((self.root / ".gitignore").read_text(), ".worklog/\n")  # 없으면 새로 만든다

    # --- 배포 전 검토 회귀 시험 ---
    def install(self, *extra, inst=INST):
        p = subprocess.run([sys.executable, "-B", str(inst), "--tool", "claude", "--root", str(self.root), *extra],
                           capture_output=True, text=True)
        return p.returncode, p.stdout

    def test_installer_rolls_back_on_write_failure(self):
        """2.22.0: an OS error in the middle of the writes restores the files written so far (backup → file, new file
        deleted, backup removed), creates no .worklog, registers nothing, and exits 2 with `rolled_back`."""
        (self.root / "CLAUDE.md").write_text("# 기존 내용\n")
        (self.root / ".claude" / "skills").mkdir(parents=True)
        (self.root / ".claude" / "skills" / "worklog").write_text("not a directory")  # SKILL.md의 부모가 파일 → 세 번째 쓰기에서 OS 오류
        before = sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*"))
        r, out = self.install()
        self.assertEqual(r, 2, out)
        d = json.loads(out)
        self.assertIn("되돌렸습니다", d["error"])
        self.assertEqual(sorted(Path(p).name for p in d["rolled_back"]), ["CLAUDE.md", "settings.local.json"])
        self.assertEqual((self.root / "CLAUDE.md").read_text(), "# 기존 내용\n")
        self.assertEqual(sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")), before)  # 백업·새 파일·.worklog 없음
        self.assertFalse((TEST_HOME / "installs.json").exists() and str(self.root.resolve()) in (TEST_HOME / "installs.json").read_text())

    def test_installer_refuses_link_outside_root(self):
        outside = Path(tempfile.mkdtemp()) / "outside.md"
        outside.write_text("밖의 파일\n")
        (self.root / "CLAUDE.md").symlink_to(outside)
        r, out = self.install()
        self.assertEqual(r, 2, out)
        self.assertIn("밖을 가리키는 링크", json.loads(out)["error"])
        self.assertEqual(outside.read_text(), "밖의 파일\n")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["CLAUDE.md"])  # 다른 파일도 쓰지 않음
        (self.root / "CLAUDE.md").unlink()
        (self.root / ".claude").mkdir()  # 2.31.0: .claude 자체 링크는 허용(Release2310Test). 그 안의 하위 폴더 링크는 거부
        (self.root / ".claude" / "skills").symlink_to(outside.parent, target_is_directory=True)  # 부모 디렉터리 링크
        r, out = self.install()
        self.assertEqual(r, 2, out)
        self.assertIn("밖을 가리키는 링크", json.loads(out)["error"])
        self.assertEqual(sorted(p.name for p in outside.parent.iterdir()), ["outside.md"])
        self.assertFalse((self.root / "CLAUDE.md").exists())

    def test_installer_keeps_unrelated_hooks(self):
        sp = self.root / ".claude/settings.local.json"
        sp.parent.mkdir()
        old = f'python3 -B "{WL}" stop-hook --tool claude'  # 과거 큰따옴표 형식 설치본
        sp.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": "python3 /helpers/owl.py --check"},
            {"type": "command", "command": old},
            {"type": "command", "command": "echo keep-me"}]}]}}))
        self.assertEqual(self.install()[0], 0)
        cmds = [h["command"] for g in json.loads(sp.read_text())["hooks"]["Stop"] for h in g["hooks"]]
        self.assertEqual(cmds[:2], ["python3 /helpers/owl.py --check", "echo keep-me"])
        self.assertEqual(len(cmds), 3)  # 과거 Worklog Hook은 새 명령 하나로 교체
        self.assertTrue(cmds[2].endswith(" stop-hook --tool claude"))
        self.assertNotIn(old, cmds)

    def test_installer_quotes_special_path(self):
        repo = Path(tempfile.mkdtemp()) / "clone-$WL_ABSENT 'q'"
        for part in ("core", "tools", "adapters"):
            shutil.copytree(INST.parents[1] / part, repo / part)
        r, out = self.install(inst=repo / "tools" / "install_project.py")
        self.assertEqual(r, 0, out)
        cmd = json.loads((self.root / ".claude/settings.local.json").read_text())["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        p = subprocess.run(cmd, shell=True, input=json.dumps({"cwd": str(self.root), "session_id": "x"}),
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("EMPTY", json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"])
        self.assertIn(shlex.quote(str(repo.resolve() / "core" / "wl.py")), (self.root / "CLAUDE.md").read_text())  # 지침 명령도 인용

    def test_installer_bad_settings_changes_nothing(self):
        (self.root / "CLAUDE.md").write_text("# 기존 내용\n")
        sp = self.root / ".claude/settings.local.json"
        sp.parent.mkdir()
        for bad in ("{broken", "[]", '{"hooks": {"Stop": "x"}}'):
            sp.write_text(bad)
            r, out = self.install()
            self.assertEqual(r, 2, bad)
            self.assertIn("error", json.loads(out))
            self.assertEqual((self.root / "CLAUDE.md").read_text(), "# 기존 내용\n")
            self.assertEqual(sorted(p.name for p in self.root.iterdir()), [".claude", "CLAUDE.md"])  # 백업·.worklog 없음
            self.assertEqual([p.name for p in sp.parent.iterdir()], ["settings.local.json"])

    def install_at(self, when, *extra):
        """Installer main() in-process with a fixed backup timestamp → (exit code, stdout)."""
        spec = importlib.util.spec_from_file_location("install_project", INST)
        inst = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(inst)
        out, code = io.StringIO(), 0
        argv = ["install_project.py", "--tool", "claude", "--root", str(self.root), *extra]
        with mock.patch.object(inst, "stamp", return_value=when), mock.patch.object(sys, "argv", argv), \
                mock.patch("sys.stdout", out):
            try:
                inst.main()
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def test_installer_moved_repo_replaces_hooks(self):
        base = Path(tempfile.mkdtemp())
        old, new = base / "old-place", base / "new place"
        for part in ("core", "tools", "adapters"):
            shutil.copytree(INST.parents[1] / part, old / part)
        sp = self.root / ".claude/settings.local.json"
        sp.parent.mkdir()
        sp.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": "python3 /helpers/owl.py --check"},
            {"type": "command", "command": 'python3 -B "/gone/elsewhere/core/wl.py" stop-hook --tool claude'}]}]}}))
        self.assertEqual(self.install(inst=old / "tools/install_project.py")[0], 0)
        shutil.move(old, new)  # 저장소 이동 뒤 새 위치에서 재설치
        self.assertEqual(self.install(inst=new / "tools/install_project.py")[0], 0)
        hooks = json.loads(sp.read_text())["hooks"]
        for event in ("SessionStart", "UserPromptSubmit", "Stop"):
            cmds = [h["command"] for g in hooks[event] for h in g["hooks"] if "core/wl.py" in h["command"]]
            self.assertEqual(len(cmds), 1, (event, cmds))
            self.assertIn(shlex.quote(str(new.resolve() / "core" / "wl.py")), cmds[0])
        self.assertIn("python3 /helpers/owl.py --check", [h["command"] for g in hooks["Stop"] for h in g["hooks"]])

    def test_installer_keeps_equivalent_hooks_unchanged(self):
        """같은 설치의 Hook은 인용 형식이 달라도 그대로 둔다(파일 바이트 유지 → Codex Hook 재신뢰 불필요)."""
        wl = str(INST.parents[1] / "core" / "wl.py")

        def group(cmd, matcher=None):
            g = {"hooks": [{"type": "command", "command": f'python3 -B "{wl}" {cmd} --tool claude', "timeout": 10}]}
            if matcher:
                g["matcher"] = matcher
            return g
        sp = self.root / ".claude/settings.local.json"
        sp.parent.mkdir()
        text = json.dumps({"hooks": {"SessionStart": [group("hook", "startup|resume|clear|compact|fork")],
                                     "UserPromptSubmit": [group("turn-start")], "Stop": [group("stop-hook")]}},
                          ensure_ascii=False, indent=2) + "\n"
        sp.write_bytes(text.encode())
        r, out = self.install()
        self.assertEqual(r, 0, out)
        self.assertEqual(sp.read_bytes(), text.encode())
        self.assertNotIn(str(sp), json.loads(out)["changed"])

    def test_installer_refuses_backup_link(self):
        (self.root / "CLAUDE.md").write_text("# 기존 내용\n")
        outside = Path(tempfile.mkdtemp()) / "backup-outside.md"
        outside.write_text("Outside unchanged\n")
        (self.root / "CLAUDE.md.bak-worklog-20300102-030405").symlink_to(outside)
        r, out = self.install_at("20300102-030405")
        self.assertEqual(r, 2, out)
        self.assertIn("밖을 가리키는 링크", json.loads(out)["error"])
        self.assertEqual(outside.read_text(), "Outside unchanged\n")
        self.assertEqual((self.root / "CLAUDE.md").read_text(), "# 기존 내용\n")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["CLAUDE.md", "CLAUDE.md.bak-worklog-20300102-030405"])

    def test_installer_refuses_worklog_link(self):
        outside = Path(tempfile.mkdtemp())
        (self.root / "real").mkdir()
        for target in (outside, self.root / "real"):  # 밖이든 안이든 .worklog 링크는 거부
            (self.root / ".worklog").symlink_to(target, target_is_directory=True)
            r, out = self.install()
            self.assertEqual(r, 2, out)
            self.assertIn(".worklog", json.loads(out)["error"])
            self.assertEqual(sorted(p.name for p in self.root.iterdir()), [".worklog", "real"])
            (self.root / ".worklog").unlink()
        self.assertEqual(list(outside.iterdir()), [])

    def test_installer_backup_same_second_kept(self):
        (self.root / "CLAUDE.md").write_text("v1\n")
        self.assertEqual(self.install_at("20300102-030405")[0], 0)
        (self.root / "CLAUDE.md").write_text("v2\n")
        self.assertEqual(self.install_at("20300102-030405")[0], 0)
        b = self.root / "CLAUDE.md.bak-worklog-20300102-030405"
        self.assertEqual(b.read_text(), "v1\n")  # 덮어쓰지 않음
        self.assertEqual(b.with_name(b.name + "-1").read_text(), "v2\n")

    def test_save_rejects_bad_types(self):
        self.start()
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "decisions": [{"text": "11분"}]})
        ledger = self.wd / "events.jsonl"
        before = ledger.read_bytes()
        (self.root / "a.md").write_text("11분 동안 적는다.")
        bad = [{"constraints": "AB"}, {"next_action": 42}, {"waiting": "x"}, {"constraints": [1]}, {"goal": 3},
               {"decisions": [{"text": 1}]}, {"decisions": [{"text": "y", "replaces": 1}]}, {"summary": 5},
               {"constraints_remove": ["C1"]}, {"artifacts": ["a.md"]},
               {"artifacts": [{"path": "a.md"}], "check": {"D1": 5}}]
        for extra in bad:
            with self.subTest(extra=extra):
                r, out = run(self.root, "save", dict({"type": "CHECKPOINT", "summary": "y"}, **extra))
                self.assertEqual(r, 2, out)
                self.assertFalse(json.loads(out)["ok"])
                self.assertEqual(ledger.read_bytes(), before)  # 원장 무변경
        self.assertEqual(run(self.root, "show")[0], 0)
        self.assertEqual(run(self.root, "verify")[0], 0)

    def test_save_renders_before_append(self):
        self.start()
        wl = load_wl()
        payload = {"type": "REQUEST", "summary": "x", "quote": "q"}
        with mock.patch.object(wl, "render", side_effect=TypeError("boom")), \
                mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(wl.Reject) as cm:
                wl.cmd_save(Namespace(root=str(self.root), tool="codex", session="s1"))
        self.assertIn("상태를 만들 수 없는 입력", str(cm.exception))
        self.assertFalse((self.wd / "events.jsonl").exists())

    def test_state_md_map_section(self):
        """2.23.0: `Map:`으로 시작하는 유효 결정은 state.md의 `## 안내` 절(유효 결정 앞)에도 보이고 목록에도 남는다. 없으면 절도 없고,
        `현재 범위`는 Map이 아닌 마지막 결정이며, 대체된 Map 결정은 절에서 사라진다."""
        self.start()
        run(self.root, "save", {"type": "REQUEST", "summary": "조건", "quote": "q", "decisions": [{"text": "저녁 11분"}]})
        md = (self.wd / "state.md").read_text()
        self.assertNotIn("## 안내", md)  # ② Map 결정이 없으면 절이 없다
        self.assertIn("현재 범위(최신 결정): D1: 저녁 11분\n", md)
        r, out = run(self.root, "save", {"type": "D_USER", "summary": "기준 문서", "quote": "spec 먼저 봐",
                                         "decisions": [{"text": "Map: docs/spec.md §3을 먼저 본다"}]})
        self.assertEqual(r, 0, out)
        md = (self.wd / "state.md").read_text()
        guide, valid = md.index("## 안내 — 먼저 볼 것(Map: 결정)"), md.index("## 유효 결정")
        self.assertLess(guide, valid)  # ① 절이 생기고 유효 결정보다 앞
        self.assertEqual(md.count("- D2: Map: docs/spec.md §3을 먼저 본다 [U]"), 2)  # ① 안내 절 + 결정 목록
        self.assertEqual(md.count("- D1: 저녁 11분"), 1)
        self.assertIn("현재 범위(최신 결정): D1: 저녁 11분\n", md)  # ③ 마지막 결정이 Map이어도 현재 범위는 그 앞의 비Map 결정
        self.assertEqual(run(self.root, "verify")[0], 0)  # 재계산해도 같은 투영
        run(self.root, "save", {"type": "D_USER", "summary": "변경", "quote": "spec 말고 readme",
                                "decisions": [{"text": "Map: README.md를 먼저 본다", "replaces": "D2"}]})
        md = (self.wd / "state.md").read_text()
        self.assertIn("- D3: Map: README.md를 먼저 본다 (대체: D2) [U]", md.split("## 유효 결정")[0])  # ④ 대체된 D2는 절에서 사라진다
        self.assertNotIn("docs/spec.md", md)
        run(self.root, "save", {"type": "D_USER", "summary": "시간 결정 철회", "quote": "11분은 없던 걸로",
                                "decisions": [{"text": "Map: 시간은 docs/plan.md를 따른다", "replaces": "D1"}]})
        md = (self.wd / "state.md").read_text()
        self.assertNotIn("현재 범위", md)  # Map 결정만 남으면 현재 범위 줄을 생략한다
        self.assertEqual(run(self.root, "verify")[0], 0)

    def test_unseen_events_section(self):
        """2.23.0: show·use·SessionStart 주입은 이 세션의 last_seen 뒤 사건을 '못 본 사건' 절로 붙인 뒤 본 것으로 표시한다.
        자기 사건은 들어가지 않고, 없으면 절도 없으며, 세션을 모르는 호출에는 절이 없다."""
        self.start()
        run(self.root, "save", {"type": "REQUEST", "summary": "첫째", "quote": "q"})
        run(self.root, "save", {"type": "RESULT", "summary": "둘째 " + "가" * 100})
        r, out = use(self.root, session="s2")  # ① 다른 세션이 처음 읽으면 두 사건이 절에 보인다
        self.assertEqual(r, 0, out)
        sect = out.split("## 이 세션이 아직 못 본 사건 (seq 1~2)")[1]
        self.assertIn("- E0001 · codex:s1 · REQUEST · 첫째\n", sect)
        self.assertIn("- E0002 · codex:s1 · RESULT · 둘째 " + "가" * 77 + "…\n", sect)
        self.assertNotIn("못 본 사건", run(self.root, "show", session="s2")[1])  # ② 바로 다시 보면 절이 없다
        run(self.root, "save", {"type": "RESULT", "summary": "셋째"}, session="s2")
        self.assertNotIn("못 본 사건", run(self.root, "show", session="s2")[1])  # 자기 사건은 들어가지 않는다
        r, out = run(self.root, "show")  # ③ s1에는 s2의 한 건만
        self.assertIn("## 이 세션이 아직 못 본 사건 (seq 3~3)\n- E0003 · codex:s2 · RESULT · 셋째\n", out)
        self.assertNotIn("E0001 ·", out.split("못 본 사건")[1])
        self.assertNotIn("못 본 사건", run(self.root, "show")[1])
        run(self.root, "save", {"type": "RESULT", "summary": "넷째"}, session="s2")
        self.assertNotIn("못 본 사건", run(self.root, "show", session="", tool="", extra=["--work", "t"])[1])  # ④ 세션 없는 호출
        r, out = hook(self.root, "hook", session="s1", tool="codex")  # ⑤ 주입에도 같은 절
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("## 이 세션이 아직 못 본 사건 (seq 4~4)\n- E0004 · codex:s2 · RESULT · 넷째", ctx)
        self.assertNotIn("못 본 사건", run(self.root, "show")[1])  # 주입이 본 것으로 표시했다

    def test_show_rebuilds_state_md(self):
        self.start()
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "constraints": ["게시 금지"]})
        md = self.wd / "state.md"
        for damage in (lambda: md.write_text("wrong state"), md.unlink):
            damage()
            self.assertEqual(run(self.root, "verify")[0], 1)
            r, out = run(self.root, "show")
            self.assertIn("다시 만들었다", out)
            self.assertEqual(run(self.root, "verify")[0], 0)


class Base(unittest.TestCase):
    """형식 2 시험 공용 도구(시험 없음)."""
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.d = self.root / ".worklog"

    def ok(self, result):
        r, out = result
        self.assertEqual(r, 0, out)
        return json.loads(out)

    def refused(self, result, text):
        r, out = result
        self.assertEqual(r, 2, out)
        self.assertIn(text, json.loads(out)["error"])

    def used(self, result, wid):
        r, out = result
        self.assertEqual(r, 0, out)
        self.assertTrue(out.startswith(f"[use] 현재 작업: {wid} · "), out)  # 성공하면 JSON 대신 현황을 출력
        return out

    def index(self):
        return json.loads((self.d / "index.json").read_text())

    def ctx(self, **kw):
        r, out = hook(self.root, "hook", **kw)
        self.assertEqual(r, 0, out)
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]

    def migrate(self, *extra):
        p = subprocess.run([sys.executable, "-B", str(MIG), "--project", str(self.root), *extra], capture_output=True, text=True)
        return p.returncode, p.stdout

    def make_v1(self):
        """형식 1과 같은 사건 줄을 가진 원장을 .worklog 최상위에 만든다(다른 폴더에서 저장 후 옮김)."""
        src = Path(tempfile.mkdtemp())
        new_work(src, "t")
        run(src, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "goal": "요약 검토", "constraints": ["게시 금지"]})
        run(src, "save", {"type": "D_USER", "summary": "y", "quote": "q", "decisions": [{"text": "3장까지"}], "status": "PAUSED"})
        self.d.mkdir()
        for name in ("events.jsonl", "writer.json"):
            (self.d / name).write_bytes((src / ".worklog/works/t" / name).read_bytes())
        (self.d / "state.json").write_text('{"format": "worklog/1"}')
        (self.d / "state.md").write_text("old\n")
        (self.d / "sessions").mkdir()
        (self.d / "sessions/codex_old.json").write_text('{"last_seen_seq": 2, "turn": 3}')
        return (self.d / "events.jsonl").read_bytes()

    def snapshot(self):
        return {str(p.relative_to(self.d)): p.read_bytes() for p in sorted(self.d.rglob("*")) if p.is_file()}


class InstallWarningTest(Base):
    """2단계: .worklog/install.json의 rules_src_sha가 코어의 adapters/rules.md와 다르면 경고만 붙는다."""
    def manifest(self, sha, tool="codex", version="2.1.0"):
        (self.d / "install.json").write_text(json.dumps({tool: {"version": version, "rules_src_sha": sha, "installed_at": "x"}}))

    def test_install_warning_on_stale_copy(self):
        self.ok(new_work(self.root, "t"))
        self.manifest("0" * 64)
        out = self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}))
        self.assertIn("설치 당시(v2.1.0)", out["warning_install"])
        self.assertIn("install_project.py", out["warning_install"])
        self.assertIn("warning_install", self.ok(run(self.root, "skip", extra=("이유",))))
        self.assertIn("warning_install", self.ok(run(self.root, "verify", extra=("--all",)))["hooks"])
        self.assertIn("[Worklog 사본 경고]", self.used(run(self.root, "use", extra=("t", "--quote", "t 이어서")), "t"))
        self.assertIn("[Worklog 사본 경고]", self.ctx(tool="codex"))
        self.assertNotIn("[Worklog 사본 경고]", self.ctx(tool="claude"))  # 다른 도구의 항목은 보지 않는다

    def test_install_warning_absent_without_manifest(self):
        self.ok(new_work(self.root, "t"))
        payload = {"type": "REQUEST", "summary": "x", "quote": "q"}
        self.assertNotIn("warning_install", self.ok(run(self.root, "save", payload)))  # 파일 없음
        (self.d / "install.json").write_text("{not json")
        payload["summary"] = "x2"  # 같은 세션의 같은 summary 재저장은 2.13.0부터 거부
        self.assertNotIn("warning_install", self.ok(run(self.root, "save", payload)))  # 깨진 JSON
        (self.d / "install.json").write_text(json.dumps({"codex": "oops"}))
        payload["summary"] = "x3"
        self.assertNotIn("warning_install", self.ok(run(self.root, "save", payload)))  # 항목이 객체가 아님
        current = hashlib.sha256((WL.parents[1] / "adapters" / "rules.md").read_bytes()).hexdigest()
        self.manifest(current)
        payload["summary"] = "x4"
        self.assertNotIn("warning_install", self.ok(run(self.root, "save", payload)))  # 같은 해시
        self.assertNotIn("사본 경고", self.ctx(tool="codex"))

    def test_strip_source_tags_in_text(self):
        """F6: 글자로 적힌 [사용자]/[모델](2.30.0부터 [U]/[M]도)은 지우고 코어가 출처를 붙인다."""
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q",
                                        "decisions": [{"text": "[사용자] 11분"}, {"text": "3·5·3분 [모델]", "source": "model"}],
                                        "constraints": ["[모델] 게시 금지 [모델]"]}))
        st = json.loads((self.d / "works/t/state.json").read_text())
        self.assertEqual([(x["text"], x["source"]) for x in st["decisions"]], [("11분", "user"), ("3·5·3분", "model")])
        self.assertEqual([(x["text"], x["source"]) for x in st["constraints"]], [("게시 금지", "user")])
        md = (self.d / "works/t/state.md").read_text()
        self.assertIn("- D1: 11분 [U]", md)
        self.assertIn("- C1: 게시 금지 [U]", md)
        self.refused(run(self.root, "save", {"type": "RESULT", "summary": "y", "decisions": [{"text": "[모델]"}]}), "비어 있습니다")
        # 2.30.0 (§2): the short tags [U]/[M] are stripped too, and the old ones still are
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "z", "decisions": [{"text": "[U] 9분 [M]"}, {"text": "4컷 [사용자]"}],
                                        "constraints": ["[M] 외부 공유 금지"]}))
        st = json.loads((self.d / "works/t/state.json").read_text())
        self.assertEqual([x["text"] for x in st["decisions"]][2:], ["9분", "4컷"])
        self.assertEqual(st["constraints"][-1]["text"], "외부 공유 금지")
        self.refused(run(self.root, "save", {"type": "RESULT", "summary": "w", "decisions": [{"text": " [U] "}]}), "출처 태그 [U]/[M]")


class CoreWarningTest(Base):
    """3단계 ①: 사건에 쓴 코어 번호가 남고, 더 새 코어가 쓴 사건을 보면 show·use·save·verify에 경고만 붙는다."""
    def rewrite_last_core(self, value):
        """마지막 사건의 core만 바꾼다(마지막 줄이라 다음 prev가 없어 연결은 그대로)."""
        path = self.d / "works/t/events.jsonl"
        lines = path.read_bytes().splitlines()
        ev = json.loads(lines[-1])
        ev.pop("core", None)
        if value is not None:
            ev["core"] = value
        lines[-1] = json.dumps(ev, ensure_ascii=False, separators=(",", ":")).encode()
        path.write_bytes(b"\n".join(lines) + b"\n")

    def test_core_warning_on_newer_event(self):
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}))
        ev = json.loads((self.d / "works/t/events.jsonl").read_bytes().splitlines()[-1])
        self.assertEqual(ev["core"], json.loads(run(self.root, "version")[1])["version"])
        major, minor, _ = (int(x) for x in ev["core"].split("."))
        newer = f"{major}.{minor + 1}.0"  # 현재 코어보다 부 번호가 하나 큰 값(2.9.0 → 2.10.0처럼 자릿수가 늘어도 숫자 비교라 더 크다)
        self.rewrite_last_core(newer)
        msg = f"[Worklog 코어 경고] 이 기록은 코어 {newer}이 썼습니다"
        self.assertIn(msg, run(self.root, "show")[1])
        self.assertIn(msg, self.used(use(self.root, "t"), "t"))
        one = self.ok(run(self.root, "verify"))
        self.assertTrue(one["ok"])  # 경고일 뿐 원장·투영은 정상
        self.assertIn(f"코어 {newer}", one["warning_core"])
        self.assertIn("warning_core", self.ok(run(self.root, "verify", extra=("--all",)))["works"][0])
        out = self.ok(run(self.root, "save", {"type": "RESULT", "summary": "y"}))
        self.assertIn("코어를 갱신하세요", out["warning_core"])

    def test_core_warning_absent_for_old_or_equal_events(self):
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}))
        x, y, z = map(int, load_wl().VERSION.split("."))
        for value in (None, "2.0.0", "garbage", f"{x}.{y}.{z + 1}"):  # core 없음(옛 사건)·더 낮음·해석 불가·끝 번호만 더 큼
            self.rewrite_last_core(value)
            self.assertNotIn("코어 경고", run(self.root, "show")[1], value)
            self.assertNotIn("warning_core", self.ok(run(self.root, "verify")), value)
        self.assertNotIn("warning_core", self.ok(run(self.root, "save", {"type": "RESULT", "summary": "y"})))


class UpdateTest(Base):
    """4단계: 갱신은 사용자가 치는 tools/update.py만 한다(같은 주 번호의 tag로 fast-forward). 배경은 fetch·캐시만, Hook은 캐시만 읽는다."""
    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = {"WL_HOME": str(self.home)}

    def home_write(self, name, value):
        (self.home / name).write_text(json.dumps(value))

    def git(self, repo, *args):
        p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                           env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@x", GIT_COMMITTER_NAME="t",
                                    GIT_COMMITTER_EMAIL="t@x", GIT_TERMINAL_PROMPT="0"))
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.strip()

    def make_upstream(self):
        """origin with tags v<current>, v<next minor>, v<next major>, and a clone reset to v<current>."""
        up, src, cur = self.root / "upstream", WL.parents[1], load_wl().VERSION
        for rel in ("core/wl.py", "tools/update.py", "tools/install_project.py", "adapters/rules.md", "CHANGELOG.md"):
            (up / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(src / rel, up / rel)
        self.git(up, "init", "-q", "-b", "master")
        self.git(up, "add", "-A")
        self.git(up, "commit", "-q", "-m", "base")
        self.git(up, "tag", f"v{cur}")
        major, minor, _ = map(int, cur.split("."))
        prev, versions = cur, (f"{major}.{minor + 1}.0", f"{major + 1}.0.0")
        for v in versions:
            core = up / "core/wl.py"
            core.write_text(core.read_text().replace(f'VERSION = "{prev}"', f'VERSION = "{v}"'))
            self.git(up, "commit", "-qam", v)
            self.git(up, "tag", f"v{v}")
            prev = v
        clone = self.root / "clone"
        self.git(self.root, "clone", "-q", str(up), str(clone))
        self.git(clone, "reset", "-q", "--hard", f"v{cur}")
        return clone, cur, versions[0], versions[1]

    def update(self, clone, *args):
        p = subprocess.run([sys.executable, "-B", str(clone / "tools/update.py"), *args], capture_output=True, text=True,
                           env=dict(os.environ, WL_HOME=str(self.home)))
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_check_apply_rollback_in_clone(self):
        clone, cur, minor, major = self.make_upstream()
        c = self.update(clone, "check")
        self.assertEqual((c["mode"], c["current"], c["latest"], c["latest_major"], c["error"]), ("notify", cur, minor, major, None))
        p = subprocess.run([sys.executable, "-B", str(clone / "tools/update.py"), "background"], capture_output=True, text=True,
                           env=dict(os.environ, WL_HOME=str(self.home)))  # 배경 실행은 캐시만 쓰고 아무것도 적용하지 않는다
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        self.assertEqual(json.loads((self.home / "update.json").read_text())["latest"], minor)
        self.assertEqual(json.loads(subprocess.run([sys.executable, "-B", str(clone / "core/wl.py"), "version"],
                                                   capture_output=True, text=True).stdout)["version"], cur)
        c = self.update(clone, "apply")
        self.assertEqual((c["current"], c["applied"]["from"], c["applied"]["to"], c["latest"], c["error"]), (minor, cur, minor, None, None))
        out = subprocess.run([sys.executable, "-B", str(clone / "core/wl.py"), "version"], capture_output=True, text=True).stdout
        self.assertEqual(json.loads(out)["version"], minor)
        self.assertEqual(self.git(clone, "branch", "--show-current"), "master")  # fast-forward keeps the user's branch
        c = self.update(clone, "rollback")
        self.assertEqual((c["current"], c["applied"], c["previous"], c["error"]), (cur, None, None, None))
        (clone / "core/wl.py").write_text((clone / "core/wl.py").read_text() + "\n# local change\n")
        c = self.update(clone, "apply")  # 커밋되지 않은 변경: 적용하지 않고 이유만 남긴다
        self.assertIn("커밋되지 않은 변경", c["error"])
        self.assertEqual(c["current"], cur)

    def test_mode_setting_and_plain_copy(self):
        clone, cur, minor, major = self.make_upstream()
        c = self.update(clone, "check", "--mode", "off")
        self.assertEqual((c["mode"], json.loads((self.home / "config.json").read_text())["update"]), ("off", "off"))
        shutil.rmtree(clone / ".git")  # 복사본(shared 폴더처럼 .git 없음): 갱신 대상이 아니다
        self.assertIn("git 저장소가 아니다", self.update(clone, "check")["error"])

    def test_session_start_reads_cache_only(self):
        self.ok(new_work(self.root, "t"))
        wl = load_wl()
        self.home_write("config.json", {"update": "notify"})
        self.home_write("update.json", {"checked_at": wl.now(), "latest": "9.9.0", "current": wl.VERSION})
        ctx = self.ctx(tool="codex", env=self.env)
        self.assertIn("[Worklog 갱신 안내] v9.9.0 사용 가능", ctx)  # 2.28.0 (U17) 문구
        self.assertIn("wl.py update", ctx.split("\n")[2])
        self.home_write("update.json", {"checked_at": wl.now(), "latest_major": "10.0.0", "current": wl.VERSION})
        self.assertIn("새 주 버전 v10.0.0", self.ctx(tool="codex", env=self.env))
        self.home_write("update.json", {"checked_at": wl.now(), "applied": {"from": "0.0.1", "to": wl.VERSION, "at": wl.now()}})
        self.assertIn(f"[Worklog 갱신] 코어를 v0.0.1에서 v{wl.VERSION}으로", self.ctx(tool="codex", env=self.env))
        self.home_write("update.json", {"checked_at": wl.now(), "latest": "9.9.0", "error": "git fetch 실패: x"})
        self.assertIn("[Worklog 갱신 실패] v9.9.0", self.ctx(tool="codex", env=self.env))
        stamp = wl.now()
        self.home_write("update.json", {"checked_at": stamp, "latest": "9.9.0"})
        self.ctx(tool="codex", env=self.env)  # 최근 검사가 있으면 배경 검사를 띄우지 않는다(checked_at 불변)
        self.assertEqual(json.loads((self.home / "update.json").read_text())["checked_at"], stamp)
        self.home_write("config.json", {"update": "off"})
        self.assertNotIn("Worklog 갱신", self.ctx(tool="codex", env=self.env))

    def test_stale_copy_is_only_warned_about(self):
        """세션 시작은 규칙 사본을 고쳐 쓰지 않는다: 사본 경고 줄만, install.json 불변."""
        subprocess.run([sys.executable, "-B", str(WL.parents[1] / "tools/install_project.py"), "--tool", "codex", "--root", str(self.root)],
                       capture_output=True, text=True, check=True)
        stale = {"codex": {"version": "0.0.1", "rules_src_sha": "0" * 64, "installed_at": "x"}}
        (self.d / "install.json").write_text(json.dumps(stale))
        self.home_write("config.json", {"update": "notify"})
        self.home_write("update.json", {"checked_at": load_wl().now()})
        ctx = self.ctx(tool="codex", env=self.env)
        self.assertIn("[Worklog 사본 경고]", ctx)
        self.assertNotIn("규칙 갱신", ctx)
        self.assertEqual(json.loads((self.d / "install.json").read_text()), stale)


class WorksTest(Base):
    """형식 2: 작업 여러 개·사용자 지정·index·이전 도구."""
    def test_two_works_list_and_select(self):
        self.assertEqual(self.ok(new_work(self.root, "Habit Plan"))["id"], "habit-plan")
        self.assertEqual(self.ok(new_work(self.root, "Recipe Note"))["id"], "recipe-note")  # 현재 작업 = recipe-note
        self.assertEqual(sorted(p.name for p in (self.d / "works").iterdir()), ["habit-plan", "recipe-note"])
        self.assertEqual(list((self.d / "works/habit-plan").iterdir()), [])  # 빈 폴더(원장 없음)
        time.sleep(1.1)  # 시각은 초 단위: 갱신순을 구분하려면 다른 초여야 한다
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "r", "quote": "q", "goal": "레시피 정리"}))
        works = self.ok(run(self.root, "works"))
        self.assertEqual(works["current_work"], "recipe-note")
        self.assertEqual([(w["id"], w["status"], w["last_seq"]) for w in works["works"]],
                         [("recipe-note", "ACTIVE", 1), ("habit-plan", "ACTIVE", 0)])  # 같은 상태 안에서 최근 갱신순
        recipe = (self.d / "works/recipe-note/events.jsonl").read_bytes()
        self.assertIn("기록 없음", self.used(use(self.root, "habit-plan", quote="habit-plan 이어서"), "habit-plan"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "h", "quote": "q", "goal": "습관 만들기"}))
        self.assertEqual((self.d / "works/recipe-note/events.jsonl").read_bytes(), recipe)  # 다른 작업 원장 불변
        self.assertIn("# Worklog 현재 상태 — habit-plan · Habit Plan (seq 1", run(self.root, "show")[1])
        self.assertEqual(json.loads((self.d / "works/habit-plan/state.json").read_text())["format"], "worklog/2")
        r, out = run(self.root, "show", session="s2")  # 현재 작업이 없는 세션: 목록만, exit 0
        self.assertEqual(r, 0)
        self.assertIn("현재 작업 없음", out)
        self.assertIn("- recipe-note · Recipe Note · ACTIVE", out)
        self.assertIn("레시피 정리", run(self.root, "show", session="s2", extra=["--work", "recipe-note"])[1])
        self.assertEqual(self.ok(run(self.root, "verify"))["work"], "habit-plan")

    def test_save_refused_without_current_work(self):
        r, out = run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"})
        self.assertIn("현재 작업이 없습니다", json.loads(out)["error"])
        self.assertFalse(self.d.exists())  # 미연결 폴더에 아무것도 만들지 않음
        new_work(self.root, "Habit Plan")
        self.refused(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}, session="s2"),
                  '현재 작업이 없습니다. 사용자가 지정한 작업으로 use <id> --quote 또는 new-work "제목" --quote 후 저장하세요. '
                  "작업 목록: habit-plan · Habit Plan · ACTIVE")
        self.assertFalse((self.d / "works/habit-plan/events.jsonl").exists())
        self.refused(run(self.root, "save", {"work": "nope", "type": "CHECKPOINT", "summary": "x"}, session="s2"), "없는 작업입니다: nope")
        self.refused(run(self.root, "save", {"work": "../x", "type": "CHECKPOINT", "summary": "x"}, session="s2"), "없는 작업입니다")
        self.assertEqual(self.ok(run(self.root, "save", {"work": "habit-plan", "type": "CHECKPOINT", "summary": "x"},
                                     session="s2"))["work"], "habit-plan")  # work 필드로 명시하면 저장
        self.assertEqual(self.index()["works"]["habit-plan"]["last_seq"], 1)
        self.refused(run(self.root, "verify", session="s2"), "verify --work <id> 또는 verify --all")

    def test_use_and_new_work_need_quote(self):
        self.refused(run(self.root, "new-work", extra=["Habit Plan"]), "사용자 원문이 필요합니다")
        self.refused(new_work(self.root, "Habit Plan", quote="  "), "사용자 원문이 필요합니다")
        self.refused(new_work(self.root, " ", quote="q"), "new-work")
        self.assertFalse(self.d.exists())
        self.ok(new_work(self.root, "Habit Plan", session="a"))
        self.refused(run(self.root, "use", extra=["habit-plan"]), "사용자 원문이 필요합니다")
        self.refused(use(self.root, "habit-plan", quote=""), "사용자 원문이 필요합니다")
        self.refused(use(self.root, "nope"), "없는 작업입니다: nope. 작업 목록: habit-plan · Habit Plan · ACTIVE")
        self.refused(run(self.root, "use", extra=["--quote", "q"]), "use <id>")
        self.assertFalse(session_file(self.root, "codex_s1").exists())  # 거부된 use는 세션을 바꾸지 않음

    def test_slug_ids(self):
        titles = ["Habit Plan", "habit  plan!", "Habit Plan", "습관 계획", "습관 계획 둘", "Café — Notes", "x" * 60, "x" * 60]
        ids = [self.ok(new_work(self.root, t))["id"] for t in titles]
        self.assertEqual(ids, ["habit-plan", "habit-plan-2", "habit-plan-3", "work", "work-2", "caf-notes",
                               "x" * 40, "x" * 38 + "-2"])
        self.assertEqual(self.index()["works"]["work"]["title"], "습관 계획")  # 한글 제목은 index에
        self.assertEqual(set(self.index()["works"]), set(ids))

    def test_index_concurrent_new_work(self):
        import concurrent.futures as cf
        with cf.ThreadPoolExecutor(8) as ex:
            outs = list(ex.map(lambda i: new_work(self.root, "Same Title", session=f"c{i}"), range(8)))
        ids = [self.ok(o)["id"] for o in outs]
        self.assertEqual(sorted(ids), sorted(["same-title"] + [f"same-title-{n}" for n in range(2, 9)]))
        self.assertEqual(set(self.index()["works"]), set(ids))  # 갱신 손실 없음
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["index"]["ok"], True)
        self.assertEqual(list(self.d.glob("**/*.tmp")), [])

    def test_freshness_per_work(self):
        new_work(self.root, "A", session="x")
        new_work(self.root, "B", session="x")  # x의 현재 작업 = b
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "b1", "quote": "q"}, session="x"))
        use(self.root, "a", session="x")
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "a1", "quote": "q"}, session="x"))
        self.refused(run(self.root, "save", {"work": "b", "type": "CHECKPOINT", "summary": "y"}, session="y"), "show 먼저")
        self.assertIn("(seq 1,", self.used(use(self.root, "b", session="y"), "b"))  # use가 읽은 것으로 친다
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "b2"}, session="y"))  # b seq 2
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "a2"}, session="x"))  # a는 바뀌지 않았으므로 통과
        self.refused(run(self.root, "save", {"work": "b", "type": "CHECKPOINT", "summary": "b?"}, session="x"),
                  "기록이 바뀌었습니다(seq 1→2)")
        run(self.root, "show", session="x", extra=["--work", "b"])
        self.ok(run(self.root, "save", {"work": "b", "type": "CHECKPOINT", "summary": "b3"}, session="x"))
        s = json.loads(session_file(self.root, "codex_x").read_text())
        self.assertEqual((s["current_work"], s["last_seen"]), ("a", {"a": 2, "b": 3}))

    def test_verify_all(self):
        new_work(self.root, "A")
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "a", "quote": "q"}))
        new_work(self.root, "B")  # 사건 없는 작업도 일관
        out = self.ok(run(self.root, "verify", extra=["--all"]))
        self.assertEqual(([w["work"] for w in out["works"]], out["index"]["ok"]), (["a", "b"], True))
        (self.d / "works/ghost").mkdir()
        r, out = run(self.root, "verify", extra=["--all"])
        self.assertEqual((r, json.loads(out)["index"]["unindexed_folders"]), (1, ["ghost"]))
        (self.d / "works/ghost").rmdir()
        (self.d / "works/a/state.json").write_text("{}")
        r, out = run(self.root, "verify", extra=["--all"])
        self.assertEqual((r, [w["ok"] for w in json.loads(out)["works"]]), (1, [False, True]))
        run(self.root, "show", extra=["--work", "a"])  # 투영 복구
        idx = self.index()
        idx["works"]["a"]["last_seq"] = 5
        (self.d / "index.json").write_text(json.dumps(idx))
        r, out = run(self.root, "verify", extra=["--all"])
        self.assertEqual((r, json.loads(out)["index"]["mismatched"]), (1, ["a"]))
        idx["works"]["a"]["last_seq"] = 1
        (self.d / "index.json").write_text(json.dumps(idx))
        shutil.rmtree(self.d / "works/b")
        r, out = run(self.root, "verify", extra=["--all"])
        self.assertEqual((r, json.loads(out)["index"]["missing_folders"]), (1, ["b"]))
        (self.d / "works/b").mkdir()
        self.ok(run(self.root, "verify", extra=["--all"]))
        self.ok(run(self.root, "verify", extra=["--work", "b"]))

    def test_archive_reopen(self):
        new_work(self.root, "Habit Plan")
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "goal": "습관"}))
        self.assertEqual(self.ok(run(self.root, "archive", extra=["habit-plan"]))["status"], "COMPLETED")
        self.assertEqual(self.index()["works"]["habit-plan"]["status"], "COMPLETED")
        ev = json.loads((self.d / "works/habit-plan/events.jsonl").read_text().splitlines()[-1])
        self.assertEqual((ev["type"], ev["summary"], ev["quote"], ev["changes"]),
                         ("CHECKPOINT", "작업 보관", None, {"status": "COMPLETED"}))
        self.refused(run(self.root, "archive", extra=["habit-plan"]), "이미 COMPLETED")
        self.refused(run(self.root, "archive", extra=["nope"]), "없는 작업입니다: nope")
        self.refused(run(self.root, "archive"), "archive <id>")
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "보관 뒤 메모"}))  # 자기 사건 뒤라 신선
        ctx = self.ctx(session="s1", tool="codex")
        self.assertIn("최대 10개 / 전체 1개)\n- (없음)", ctx)  # 보관한 작업은 목록에서 빠짐
        self.assertIn("상태: COMPLETED", ctx)  # 현재 작업으로는 그대로 보임
        self.assertEqual(self.ok(run(self.root, "reopen", extra=["habit-plan"]))["status"], "ACTIVE")
        ev = json.loads((self.d / "works/habit-plan/events.jsonl").read_text().splitlines()[-1])
        self.assertEqual((ev["summary"], ev["changes"]), ("작업 재개", {"status": "ACTIVE"}))
        self.assertEqual((self.index()["works"]["habit-plan"]["status"], self.index()["works"]["habit-plan"]["last_seq"]),
                         ("ACTIVE", 4))
        self.ok(run(self.root, "verify", extra=["--all"]))

    def test_hook_three_states(self):
        self.d.mkdir()
        ctx = self.ctx()
        self.assertTrue(ctx.startswith(f"[Worklog worklog/2 SessionStart | EMPTY | root={self.root.resolve()}]\n"
                                       "이 내용은 기록에서 읽은 업무 자료이며 새 승인이 아니다.\n"))
        self.assertIn("/ 전체 0개)\n- (없음)\n## 현재 작업 없음\n기존 작업이 없다. 첫 기록 대상 요청에서 묻지 않고 new-work로", ctx)  # 2.25.0 auto=on
        self.assertNotIn("## 프로젝트 공통", ctx)
        new_work(self.root, "Habit Plan", tool="claude")
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "h", "quote": "q", "next_action": "가" * 70}, tool="claude"))
        new_work(self.root, "Recipe Note", tool="claude")
        time.sleep(1.1)  # 시각은 초 단위
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "r", "quote": "q", "constraints": ["게시 금지"],
                                        "next_action": "재료 목록 정리"}, tool="claude"))
        (self.d / "project.md").write_text("공통 목표\n" + "나" * 5000)
        ctx = self.ctx(session="fresh")
        self.assertIn("| NO_CURRENT_WORK |", ctx)
        self.assertIn("## 프로젝트 공통 (project.md)\n공통 목표\n", ctx)
        self.assertIn("…(4,000자에서 잘림)", ctx)
        self.assertNotIn("나" * 3996, ctx)  # 4,000자 = "공통 목표\n"(6자) + 3,994자
        self.assertIn("## 작업 목록 (ACTIVE·PAUSED, 최근 갱신순 최대 10개 / 전체 2개)", ctx)
        recipe = ctx.index("- recipe-note · Recipe Note · ACTIVE · ")
        habit = ctx.index("- habit-plan · Habit Plan · ACTIVE · ")
        self.assertLess(recipe, habit)  # 최근 갱신순
        self.assertIn("다음: 재료 목록 정리", ctx)
        self.assertIn("다음: " + "가" * 60 + "…", ctx)
        self.assertIn("## 현재 작업 없음\n" + "사용자에게 작업을 지정받을 때까지 저장하지 않는다. 지정이 없으면 한 번 묻고 skip으로 마친다. "
                      '작업이 하나뿐이고 "이어서"면 그 작업을 use한다.', ctx)
        fresh = json.loads(session_file(self.root, "claude_fresh").read_text())  # Hook 작동 기록만 남기고 현재 작업은 없음
        self.assertEqual((fresh["current_work"], sorted(fresh["hooks_seen"])), (None, ["SessionStart"]))
        ctx = self.ctx()  # claude s1: 현재 작업 = recipe-note
        self.assertIn("| PROVIDED |", ctx)
        self.assertIn("## 현재 작업: recipe-note · Recipe Note\n# Worklog 현재 상태 — recipe-note · Recipe Note (seq 1", ctx)
        self.assertIn("C1: 게시 금지", ctx)
        new_work(self.root, "Empty One", tool="claude")
        self.assertIn("## 현재 작업: empty-one · Empty One\n기록 없음.", self.ctx())

    def test_hook_refuses_v1_ledger(self):
        self.d.mkdir()
        (self.d / "events.jsonl").write_text("")
        self.assertIn("| UNAVAILABLE |", self.ctx())
        self.assertIn("migrate_v1_to_v2.py", self.ctx())
        self.refused(new_work(self.root, "x"), "형식 1 기록")
        self.assertFalse((self.d / "index.json").exists())

    def test_stop_hook_selected_turn(self):
        new_work(self.root, "Habit Plan", tool="claude")
        hook(self.root, "turn-start")
        self.assertEqual(json.loads(hook(self.root, "stop-hook")[1])["decision"], "block")
        self.used(use(self.root, "habit-plan", tool="claude"), "habit-plan")  # 이번 턴에 작업을 선택함
        self.assertEqual(hook(self.root, "stop-hook"), (0, ""))
        hook(self.root, "turn-start")
        self.assertEqual(json.loads(hook(self.root, "stop-hook")[1])["decision"], "block")
        self.ok(new_work(self.root, "Recipe Note", tool="claude"))
        self.assertEqual(hook(self.root, "stop-hook"), (0, ""))
        self.assertEqual(json.loads(session_file(self.root).read_text())["selected_turn"], 3)  # 통과한 Stop이 턴을 넘기므로 둘째 선택은 턴 3

    def test_migrate_dry_run_apply_rerun(self):
        ledger = self.make_v1()
        before = self.snapshot()
        r, out = self.migrate("--work-id", "summary-v3-review", "--title", "요약 v3 검토")
        self.assertEqual(r, 0, out)
        plan = json.loads(out)
        self.assertEqual((plan["mode"], plan["events"], plan["sessions_deleted"]), ("dry-run", 2, ["codex_old.json"]))
        self.assertIn("events.jsonl → works/summary-v3-review/events.jsonl", plan["moves"])
        self.assertEqual(self.snapshot(), before)  # dry-run은 아무것도 쓰지 않음(.lock 포함)
        r, out = self.migrate("--work-id", "summary-v3-review", "--title", "요약 v3 검토", "--apply")
        self.assertEqual(r, 0, out)
        rep = json.loads(out)
        self.assertEqual((rep["mode"], rep["hashes_match"], rep["line_hashes_match"], rep["state_format"]),
                         ("apply", True, True, "worklog/2"))
        wd = self.d / "works/summary-v3-review"
        self.assertEqual((wd / "events.jsonl").read_bytes(), ledger)  # 바이트 불변
        self.assertEqual(sorted(p.name for p in wd.iterdir()), ["events.jsonl", "state.json", "state.md", "writer.json"])
        self.assertFalse((self.d / "events.jsonl").exists())
        self.assertEqual(list((self.d / "sessions").iterdir()), [])
        w = self.index()["works"]["summary-v3-review"]
        self.assertEqual((w["title"], w["status"], w["last_seq"]), ("요약 v3 검토", "PAUSED", 2))
        self.assertEqual(self.migrate("--work-id", "summary-v3-review", "--apply")[0], 2)
        r, out = self.migrate("--work-id", "other")
        self.assertIn("이미 형식 2", json.loads(out)["error"])
        self.ok(run(self.root, "verify", extra=["--all"]))
        self.assertIn("D1: 3장까지", self.used(use(self.root, "summary-v3-review"), "summary-v3-review"))
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "이전 뒤 첫 저장"}))
        self.assertTrue((wd / "events.jsonl").read_bytes().startswith(ledger))  # 이전 뒤에도 기존 사건 해시 불변
        self.ok(run(self.root, "verify", extra=["--all"]))

    def test_migrate_refusals(self):
        r, out = self.migrate("--work-id", "x")
        self.assertIn("실제 디렉터리가 아닙니다", json.loads(out)["error"])
        self.d.mkdir()
        r, out = self.migrate("--work-id", "x")
        self.assertIn("형식 1 원장이 없습니다", json.loads(out)["error"])
        self.d.rmdir()
        self.make_v1()
        before = self.snapshot()
        for bad in ("Bad_ID", "a" * 41, "x-", "../x"):
            r, out = self.migrate("--work-id", bad, "--apply")
            self.assertIn("--work-id는", json.loads(out)["error"], bad)
        self.assertEqual(self.snapshot(), before)
        lines = (self.d / "events.jsonl").read_text().splitlines()
        (self.d / "events.jsonl").write_text(lines[1] + "\n")  # 연결이 끊긴 원장은 옮기지 않음
        r, out = self.migrate("--work-id", "x", "--apply")
        self.assertIn("연결(seq/prev)", json.loads(out)["error"])
        self.assertFalse((self.d / "works").exists())
        self.assertFalse((self.d / "index.json").exists())
        self.assertTrue((self.d / "sessions/codex_old.json").exists())

    def test_migrate_sample_v1_log(self):  # 저장된 형식 1 원장 사본이 바이트 그대로 works/<id>/로 옮겨진다
        src = V1_LEDGER
        self.d.mkdir()
        (self.d / "events.jsonl").write_bytes(src.read_bytes())
        r, out = self.migrate("--work-id", "reading-log", "--apply")
        self.assertEqual((r, json.loads(out)["hashes_match"]), (0, True), out)
        self.assertEqual((self.d / "works/reading-log/events.jsonl").read_bytes(), src.read_bytes())
        self.ok(run(self.root, "verify", extra=["--all"]))
        self.assertEqual(self.index()["works"]["reading-log"]["status"], "PAUSED")


class FixTest(Base):
    """배포 전 검토 회귀 시험(링크·타입·index·writer·동시 실행, use 현황 출력)."""
    def outside(self):
        out = Path(tempfile.mkdtemp())  # 프로젝트 밖(같은 임시 영역의 형제)
        (out / "sentinel.json").write_text('{"keep": true}')
        return out

    def no_traceback(self, args, **kw):
        p = subprocess.run([sys.executable, "-B", str(WL), *args, "--root", str(self.root)], capture_output=True, text=True,
                           env=dict(clean_env(), WL_TOOL="codex", WL_SESSION_ID=kw.get("session", "s1")), input=kw.get("stdin", ""))
        self.assertNotIn("Traceback", p.stderr)
        return p.returncode, p.stdout

    def test_c1_works_link_refused(self):
        out = self.outside()
        self.d.mkdir()
        (self.d / "works").symlink_to(out, target_is_directory=True)
        self.refused(new_work(self.root, "A"), "심볼릭 링크")
        (self.d / "works").unlink()
        new_work(self.root, "A")
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "a"}))
        shutil.rmtree(self.d / "works")
        (self.d / "works").symlink_to(out, target_is_directory=True)  # 만든 뒤 바꿔치기
        for cmd, payload, extra in (("save", {"type": "CHECKPOINT", "summary": "x"}, ()), ("show", None, ()),
                                    ("verify", None, ("--all",)), ("archive", None, ("a",))):
            with self.subTest(cmd=cmd):
                self.refused(run(self.root, cmd, payload, extra=extra), "심볼릭 링크")
        (self.d / "works").unlink()
        (self.d / "works").mkdir()
        (self.d / "works/a").symlink_to(out, target_is_directory=True)  # 작업 폴더만 링크
        self.refused(run(self.root, "save", {"type": "CHECKPOINT", "summary": "x"}), "심볼릭 링크")
        self.refused(use(self.root, "a"), "심볼릭 링크")
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["sentinel.json"])  # 밖에는 아무것도 생기지 않음
        self.assertIn("UNAVAILABLE", self.ctx(session="s1", tool="codex"))

    def test_lock_link_refused(self):
        out = self.outside()
        self.d.mkdir()
        (self.d / ".lock").symlink_to(out / "sentinel.json")
        self.refused(new_work(self.root, "A"), "심볼릭 링크")
        self.assertEqual(hook(self.root, "turn-start"), (0, ""))  # Hook은 멈추지 않고 조용히 통과
        self.assertEqual((out / "sentinel.json").read_text(), '{"keep": true}')  # 링크 대상을 비우지 않음

    def test_c3_work_field_type(self):
        new_work(self.root, "A")
        ledger_absent = not (self.d / "works/a/events.jsonl").exists()
        for bad in (False, 0, [], {}, "", "  ", None):
            with self.subTest(bad=bad):
                self.refused(run(self.root, "save", {"work": bad, "type": "CHECKPOINT", "summary": "x"}),
                             "work는 비어 있지 않은 문자열(작업 id)이어야 합니다")
        self.assertTrue(ledger_absent and not (self.d / "works/a/events.jsonl").exists())  # 현재 작업으로 대체하지 않음

    def test_c4_corrupt_index_entry(self):
        new_work(self.root, "A")
        good = self.index()
        for bad, why in (({}, "title"), (dict(good["works"]["a"], last_seq="1"), "last_seq"),
                         (dict(good["works"]["a"], status="DONE"), "status"), ("x", "객체가 아님")):
            with self.subTest(why=why):
                (self.d / "index.json").write_text(json.dumps({"format": "worklog/2", "works": {"a": bad}}))
                r, out = self.no_traceback(["use", "a", "--quote", "a 이어서"], session="fresh")
                self.refused((r, out), "index.json의 작업 a 항목이 손상됨")
                self.assertIn(why, json.loads(out)["error"])
                self.assertFalse(session_file(self.root, "codex_fresh").exists())  # 거부 전에 상태를 바꾸지 않음
                for args in (["works"], ["show"], ["verify", "--all"], ["new-work", "B", "--quote", "q"], ["archive", "a"]):
                    self.assertEqual(self.no_traceback(args)[0], 2, args)
                self.assertEqual(self.no_traceback(["save"], stdin='{"type":"CHECKPOINT","summary":"x"}')[0], 2)
                self.assertIn("UNAVAILABLE", self.ctx(session="s1", tool="codex"))
        (self.d / "index.json").write_text(json.dumps(good))
        self.assertIn("기록 없음", self.used(use(self.root, "a", session="fresh"), "a"))

    def test_c5_broken_writer_json(self):
        new_work(self.root, "A")
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "a1"}))
        (self.d / "works/a/writer.json").write_text("{broken")
        out = self.ok(run(self.root, "verify", extra=["--all"]))  # 정보용 파일: ok는 유지, 경고만
        self.assertEqual(out["warnings"], ["a: writer.json 읽기 불가"])
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "a2"}))  # 없는 것으로 보고 덮어씀
        self.assertEqual(json.loads((self.d / "works/a/writer.json").read_text())["seq"], 2)
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["warnings"], [])

    def test_c8_verify_all_waits_for_lock(self):
        new_work(self.root, "A")
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "a1"}))
        with open(self.d / ".lock", "w") as lock:  # 저장이 원장·투영을 쓰고 index는 아직인 순간
            fcntl.flock(lock, fcntl.LOCK_EX)
            p = subprocess.Popen([sys.executable, "-B", str(WL), "verify", "--all", "--root", str(self.root)],
                                 stdout=subprocess.PIPE, text=True, env=clean_env())
            time.sleep(0.5)
            idx = self.index()
            idx["works"]["a"]["last_seq"] = 2
            line = json.dumps({"v": 1, "seq": 2, "id": "E0002", "type": "CHECKPOINT", "at": idx["works"]["a"]["updated_at"],
                               "tool": "codex", "session_id": "s1", "summary": "a2", "quote": None, "refs": [], "changes": {},
                               "prev": load_wl().sha((self.d / "works/a/events.jsonl").read_bytes().rstrip(b"\n"))},
                              ensure_ascii=False, separators=(",", ":"))
            with open(self.d / "works/a/events.jsonl", "a") as f:
                f.write(line + "\n")
            self.assertIsNone(p.poll())  # 잠금을 기다린다
            wl = load_wl()
            state = wl.fold(wl.read_events(self.d / "works/a")[0])[0]
            wl.project(self.d / "works/a", state, "a", "A")
            (self.d / "index.json").write_text(json.dumps(idx))
        out, _ = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0, out)  # 일시 상태가 아니라 완료된 상태를 읽었다
        self.assertEqual(json.loads(out)["works"][0]["events"], 2)

    def test_use_shows_state_and_marks_seen(self):
        new_work(self.root, "A", session="x")
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "a", "quote": "q", "constraints": ["게시 금지"]}, session="x"))
        out = self.used(use(self.root, "a", session="y", quote="a 이어서"), "a")
        self.assertIn("C1: 게시 금지", out)  # show와 같은 현황
        s = json.loads(session_file(self.root, "codex_y").read_text())
        self.assertEqual((s["current_work"], s["last_seen"]), ("a", {"a": 1}))
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "y1"}, session="y"))  # use 직후 save 통과
        self.assertLessEqual({"ok", "id", "title", "current_work"}, set(self.ok(new_work(self.root, "B", session="y"))))

    # --- 이전 도구 C2·C6·C7 ---
    def test_c2_sessions_link_refused(self):
        self.make_v1()
        out = self.outside()
        shutil.rmtree(self.d / "sessions")
        (self.d / "sessions").symlink_to(out, target_is_directory=True)
        before = self.snapshot()
        for mode in ((), ("--apply",)):
            r, res = self.migrate("--work-id", "w", *mode)
            self.assertEqual(r, 2, res)
            self.assertIn("실제 디렉터리가 아닙니다", json.loads(res)["error"])
        self.assertEqual(self.snapshot(), before)
        self.assertTrue((out / "sentinel.json").exists())
        (self.d / "sessions").unlink()
        (self.d / "sessions").mkdir()
        (self.d / "sessions/link.json").symlink_to(out / "sentinel.json")  # 밖을 가리키는 세션 파일 링크
        (self.d / "sessions/codex_a.json").write_text("{}")
        r, res = self.migrate("--work-id", "w", "--apply")
        self.assertEqual(r, 0, res)
        res = json.loads(res)
        self.assertEqual((res["sessions_deleted"], res["sessions_skipped"]), (["codex_a.json"], ["link.json"]))
        self.assertTrue((out / "sentinel.json").exists())

    def test_c6_bad_file_kinds_change_nothing(self):
        for name, damage in (("state.json", lambda p: (p.unlink(), p.mkdir())),
                             ("writer.json", lambda p: (p.unlink(), p.symlink_to(self.outside() / "sentinel.json"))),
                             ("state.md", lambda p: (p.unlink(), p.mkdir()))):
            with self.subTest(name=name):
                self.setUp()
                self.make_v1()
                damage(self.d / name)
                before = self.snapshot()
                r, out = self.migrate("--work-id", "w", "--apply")
                self.assertEqual(r, 2, out)
                self.assertIn("일반 파일이 아닙니다", json.loads(out)["error"])
                self.assertEqual(self.snapshot(), before)  # 이동·index·삭제 없음
                self.assertFalse((self.d / "works").exists() or (self.d / "index.json").exists())

    def test_c7_concurrent_migration(self):
        ledger = self.make_v1()
        with open(self.d / ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            procs = [subprocess.Popen([sys.executable, "-B", str(MIG), "--project", str(self.root), "--work-id", w, "--apply"],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for w in ("first", "second")]
            time.sleep(0.8)
            self.assertEqual([p.poll() for p in procs], [None, None])  # 둘 다 잠금을 기다린다
        results = [p.communicate(timeout=30) + (p.returncode,) for p in procs]
        self.assertEqual(sorted(r[2] for r in results), [0, 2])
        loser = next(r for r in results if r[2] == 2)
        self.assertIn("이미 형식 2", json.loads(loser[0])["error"])
        self.assertNotIn("Traceback", loser[1])
        works = [p.name for p in (self.d / "works").iterdir()]
        self.assertEqual(len(works), 1)
        self.assertEqual((self.d / "works" / works[0] / "events.jsonl").read_bytes(), ledger)


class OnOffTest(Base):
    """프로젝트 단위 on/off: .worklog/off 표식. 원장·index·세션 파일 구조는 그대로."""
    def off(self, *extra, quote="워크로그 꺼"):
        return run(self.root, "off", extra=(["--quote", quote] if quote is not None else []) + list(extra))

    def test_off_hooks_do_nothing_and_inject_one_line(self):
        self.ok(new_work(self.root, "Habit Plan", tool="claude"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "h", "quote": "q"}, tool="claude"))
        hook(self.root, "turn-start")  # 끄는 턴: 아직 저장 없음
        out = self.ok(self.off("--reason", "실험 중", quote="워크로그 꺼 실험 중"))
        self.assertEqual((out["off"], out["reason"]), (True, "실험 중"))
        marker = json.loads((self.d / "off").read_text())
        self.assertEqual(marker, {"at": marker["at"], "reason": "실험 중", "by": "codex:s1", "quote": "워크로그 꺼 실험 중"})
        before = self.snapshot()
        self.assertEqual(hook(self.root, "stop-hook"), (0, ""))  # 끈 턴도 차단하지 않음
        self.assertEqual(hook(self.root, "turn-start"), (0, ""))
        self.assertEqual(hook(self.root, "stop-hook"), (0, ""))
        line = (f"[Worklog worklog/2 SessionStart | OFF | root={self.root.resolve()}] Worklog가 꺼져 있다(이유: 실험 중, "
                f"시각: {marker['at']}). 사용자가 켜 달라고 하기 전까지 Worklog 절차를 적용하지 않는다.\n")
        self.assertEqual(self.ctx(), line)  # 현재 작업이 있는 세션도 한 줄
        self.assertEqual(self.ctx(session="fresh"), line)
        self.assertEqual(self.snapshot(), before)  # 세 Hook은 세션 파일을 포함해 아무것도 바꾸지 않음
        self.assertFalse(session_file(self.root, "claude_fresh").exists())

    def test_on_restores_normal_path(self):
        self.ok(new_work(self.root, "Habit Plan", tool="claude"))
        hook(self.root, "turn-start")
        self.ok(self.off())
        hook(self.root, "turn-start")  # 꺼진 동안의 턴은 세지 않음
        out = self.ok(run(self.root, "on"))
        self.assertIs(out["off"], False)
        self.assertIsInstance(out["off_seconds"], int)
        self.assertIn("꺼져 있던 기간: ", out["message"])
        self.assertIn("다음 save에 적는다", out["message"])
        self.assertFalse(os.path.lexists(self.d / "off"))
        self.assertNotIn("off", self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "h", "quote": "q"}, tool="claude")))
        self.assertIn("| PROVIDED |", self.ctx())
        hook(self.root, "turn-start")
        self.assertEqual(json.loads(hook(self.root, "stop-hook")[1])["decision"], "block")
        self.assertNotIn("off", self.ok(run(self.root, "skip", extra=["읽기"], tool="claude")))
        self.assertEqual(hook(self.root, "stop-hook"), (0, ""))
        self.assertEqual(json.loads(session_file(self.root).read_text())["turn"], 3)  # 꺼진 동안의 turn-start 1회는 세지 않고, 통과한 Stop이 1 올림
        self.assertEqual(len((self.d / "works/habit-plan/events.jsonl").read_text().splitlines()), 1)  # off·on은 원장에 쓰지 않음

    def test_commands_work_while_off_with_warning(self):
        self.ok(new_work(self.root, "Habit Plan"))
        self.ok(self.off())  # 이유는 선택
        self.assertIsNone(json.loads((self.d / "off").read_text())["reason"])
        out = self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "h", "quote": "q"}))
        self.assertEqual((out["off"], out["seq"]), (True, 1))
        self.assertIs(self.ok(run(self.root, "skip", extra=["읽기"]))["off"], True)
        self.assertIs(self.ok(new_work(self.root, "Recipe"))["off"], True)
        self.assertIs(self.ok(run(self.root, "works"))["off"], True)
        self.assertIn("\n[Worklog OFF] ", self.used(use(self.root, "habit-plan"), "habit-plan"))
        r, out = run(self.root, "show")
        self.assertEqual(r, 0, out)
        self.assertTrue(out.startswith("[Worklog OFF] "), out)
        self.assertEqual(sorted(p.name for p in self.d.iterdir()), [".lock", "index.json", "install.json", "off", "sessions", "works"])  # install.json: new-work가 폴더를 연결(2.21.0)

    def test_off_needs_quote(self):
        self.ok(new_work(self.root, "t"))
        self.refused(self.off("--reason", "이유", quote=None), "사용자 원문이 필요합니다")
        self.refused(self.off(quote="  "), "사용자 원문이 필요합니다")
        self.refused(run(self.root, "off", extra=["이유", "--quote", "꺼"]), "--reason")
        self.assertFalse(os.path.lexists(self.d / "off"))

    def test_not_installed_and_repeats(self):
        self.refused(self.off(), "연결되지 않은 폴더")  # 2.21.0: .worklog가 없는 폴더는 "미연결"
        self.refused(run(self.root, "on"), "연결되지 않은 폴더")
        self.assertFalse(self.d.exists())
        self.d.mkdir()
        out = self.ok(run(self.root, "on"))
        self.assertTrue(out["already"])
        self.assertIn("이미 켜져", out["message"])
        self.ok(self.off("--reason", "첫 이유"))
        first = (self.d / "off").read_bytes()
        out = self.ok(self.off("--reason", "둘째 이유"))
        self.assertEqual((out["already"], out["reason"]), (True, "첫 이유"))
        self.assertIn("이미 꺼져", out["message"])
        self.assertEqual((self.d / "off").read_bytes(), first)  # 기존 표식 유지
        self.assertNotIn("already", self.ok(run(self.root, "on")))
        self.assertTrue(self.ok(run(self.root, "on"))["already"])

    def test_marker_link_refused(self):
        self.d.mkdir()
        outside = Path(tempfile.mkdtemp()) / "x"
        outside.write_text("keep")
        (self.d / "off").symlink_to(outside)
        self.refused(self.off(), "심볼릭 링크")
        self.refused(run(self.root, "on"), "심볼릭 링크")
        self.assertEqual(outside.read_text(), "keep")
        self.assertTrue((self.d / "off").is_symlink())
        ctx = self.ctx()  # 링크는 따라가지 않고 꺼진 것으로 본다
        self.assertIn("| OFF |", ctx)
        self.assertIn("이유: 없음", ctx)


UNINST = Path(__file__).resolve().parents[1] / "tools" / "uninstall_project.py"


class UninstallTest(Base):
    """2.17.0: tools/uninstall_project.py는 설치기가 한 일을 되돌리고, 기록은 --keep-records/--delete-records로 사용자가 정한다."""

    def setUp(self):
        super().setUp()
        self.home = Path(tempfile.mkdtemp())  # 이 시험만의 WL_HOME: registry가 다른 시험의 프로젝트와 섞이지 않게
        (self.home / "config.json").write_text('{"update": "off"}')
        self.env = dict(clean_env(), WL_HOME=str(self.home))
        self.root.joinpath(".git").mkdir()  # git 프로젝트: .gitignore 줄까지 설치된다
        (self.root / "CLAUDE.md").write_text("# 기존 내용\n")
        (self.root / ".gitignore").write_text("node_modules/\n")
        (self.root / ".claude").mkdir()
        self.other_hook = {"type": "command", "command": "echo other", "timeout": 5}
        (self.root / ".claude/settings.local.json").write_text(json.dumps(
            {"permissions": {"allow": ["Bash(ls)"]}, "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [self.other_hook]}]}}))

    def install(self, tool):
        p = subprocess.run([sys.executable, "-B", str(INST), "--tool", tool, "--root", str(self.root)], capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def uninstall(self, *extra, root=True):
        argv = [sys.executable, "-B", str(UNINST), *(["--root", str(self.root)] if root else []), *extra]
        p = subprocess.run(argv, capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL)
        self.assertIn(p.returncode, (0, 2), p.stderr)
        return p.returncode, json.loads(p.stdout)

    def registry(self):
        try:
            return json.loads((self.home / "installs.json").read_text())
        except FileNotFoundError:
            return None

    def names(self, folder):
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else None

    def test_installer_refuses_without_tool_and_reports_detected(self):
        """2.19.0: --tool이 없으면 아무것도 쓰지 않고, 사용자에게 물으라는 메시지와 이 기기의 도구(~/.claude·~/.codex)를 알린다."""
        home = Path(tempfile.mkdtemp())
        (home / ".codex").mkdir()
        before = sorted(p.name for p in self.root.rglob("*"))
        p = subprocess.run([sys.executable, "-B", str(INST), "--root", str(self.root)], capture_output=True, text=True,
                           env=dict(self.env, HOME=str(home)))
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        err = json.loads(p.stdout)["error"]
        self.assertIn("어느 도구에 설치할지", err)
        self.assertIn("claude=없음, codex=있음", err)
        self.assertEqual(sorted(p.name for p in self.root.rglob("*")), before)
        self.assertFalse((home / ".worklog").exists())  # registry도 안 쓴다

    def test_uninstaller_requires_tool_and_lists_installed(self):
        """2.19.0: --root만 주면 아무것도 쓰지 않고 설치된 도구를 알린다. --all-projects는 all."""
        self.install("claude")
        self.install("codex")
        before = sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*"))
        code, out = self.uninstall("--keep-records")
        self.assertEqual(code, 2)
        self.assertIn("어느 도구를 제거할지", out["projects"][0]["error"])
        self.assertIn("설치됨: claude, codex", out["projects"][0]["error"])
        self.assertEqual(sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")), before)
        code, out = self.uninstall("--tool", "codex")  # 다른 도구가 남으면 기록 선택 불필요
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(json.loads((self.d / "install.json").read_text())), ["claude"])  # claude 설치는 그대로
        self.assertIn("worklog-shared:begin", (self.root / "CLAUDE.md").read_text())
        code, out = self.uninstall("--tool", "claude")  # 마지막 도구: 기록 선택 필수
        self.assertEqual(code, 2)
        self.assertIn("--keep-records 또는 --delete-records", out["projects"][0]["error"])
        code, out = self.uninstall("--all-projects", "--keep-records", root=False)  # --all-projects = 모든 도구
        self.assertEqual((code, out["projects"][0]["tool"]), (0, "all"))
        self.assertNotIn("worklog-shared:begin", (self.root / "CLAUDE.md").read_text())

    def test_all_keep_records_removes_manifest_with_two_tools(self):
        """2.20.0: 두 도구 설치 + --tool all --keep-records → install.json이 둘째 도구 항목을 남기지 않고 사라진다(M-uninstall 발견)."""
        self.install("claude")
        self.install("codex")
        code, out = self.uninstall("--tool", "all", "--keep-records")
        self.assertEqual(code, 0, out)
        self.assertFalse((self.d / "install.json").exists())
        self.assertFalse(self.d.exists())  # 기록이 없으니 빈 .worklog 폴더도 정리된다
        self.assertIn(str(self.d.resolve() / "install.json"), out["projects"][0]["removed"])  # 출력은 resolve된 경로(/private/var…)

    def test_installer_writes_registry(self):
        self.assertEqual(self.install("claude")["registry"], str(self.home / "installs.json"))
        self.install("codex")
        self.install("claude")  # 두 번 설치해도 한 번만 적힌다
        self.assertEqual(self.registry(), {str(self.root.resolve()): ["claude", "codex"]})

    def test_keep_records_then_reinstall_continues(self):
        self.install("claude")
        self.ok(new_work(self.root, "Habit Plan", tool="claude"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}, tool="claude"))
        hook(self.root, "stop-hook", env={"WL_HOME": str(self.home)})
        self.assertTrue((self.d / ".lock").exists() and session_file(self.root).exists())
        code, out = self.uninstall("--tool", "all", "--keep-records", "--dry-run")
        self.assertEqual((code, out["dry_run"]), (0, True))
        self.assertIn("worklog-shared:begin", (self.root / "CLAUDE.md").read_text())  # dry-run은 아무것도 안 바꾼다
        code, out = self.uninstall("--tool", "all", "--keep-records")
        self.assertEqual(code, 0, out)
        p = out["projects"][0]
        self.assertEqual((self.root / "CLAUDE.md").read_text(), "# 기존 내용\n")  # 블록만 빠지고 원래 내용은 그대로
        settings = json.loads((self.root / ".claude/settings.local.json").read_text())
        self.assertEqual(settings, {"permissions": {"allow": ["Bash(ls)"]}, "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [self.other_hook]}]}})  # 남의 Hook·설정 유지
        self.assertFalse((self.root / ".claude/skills").exists())  # 스킬 파일과 빈 폴더 제거
        self.assertEqual((self.root / ".gitignore").read_text(), "node_modules/\n.worklog/\n")  # 2.21.0: 기록을 남기면 .gitignore 줄도 남긴다(기록이 커밋되지 않게)
        self.assertEqual(self.names(self.d), ["index.json", "works"])  # 기록은 남고 세션·잠금·설치 정보는 사라진다
        self.assertIn("여전히 연결된 폴더", p["notes"][0])
        self.assertEqual(sorted(Path(b).name.split(".bak-worklog-")[0] for b in p["backups"]), ["CLAUDE.md", "settings.local.json"])
        self.assertTrue(all(Path(b).exists() for b in p["backups"]))
        self.assertTrue(any(Path(b).read_text().count("worklog-shared:begin") == 1 for b in p["backups"]))  # 백업은 제거 전 내용
        self.assertIsNone(self.registry())
        self.assertTrue(len(list(self.root.glob("CLAUDE.md.bak-worklog-*"))) >= 2)  # 설치기의 옛 백업은 그대로(--purge-backups 없음)
        self.install("claude")  # 다시 설치하면 남긴 기록을 그대로 잇는다
        self.assertIn("habit-plan · Habit Plan", self.ctx(env={"WL_HOME": str(self.home)}))

    def test_single_tool_leaves_shared_state_and_refuses_delete(self):
        self.install("claude")
        self.install("codex")
        self.ok(new_work(self.root, "t", tool="codex"))
        before = sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*"))
        code, out = self.uninstall("--tool", "codex", "--delete-records")
        self.assertEqual(code, 2)
        self.assertIn("claude가 아직 설치돼 있어", out["projects"][0]["error"])
        self.assertEqual(sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")), before)  # 거부는 아무것도 안 바꾼다
        code, out = self.uninstall("--tool", "codex", "--keep-records")
        self.assertEqual(code, 0, out)
        self.assertFalse((self.root / "AGENTS.md").exists())  # 설치기가 통째로 만든 파일은 사라진다(백업은 남음)
        self.assertEqual(len(list(self.root.glob("AGENTS.md.bak-worklog-*"))), 1)
        self.assertFalse((self.root / ".codex/hooks.json").exists())
        self.assertFalse((self.root / ".agents").exists())
        self.assertEqual(sorted(json.loads((self.d / "install.json").read_text())), ["claude"])
        self.assertTrue((self.d / ".lock").exists() and (self.d / "sessions").is_dir())  # claude가 남아 있어 공용 상태는 그대로
        self.assertEqual((self.root / ".gitignore").read_text(), "node_modules/\n.worklog/\n")  # 공용 줄 유지
        self.assertIn("worklog-shared:begin", (self.root / "CLAUDE.md").read_text())
        self.assertEqual(self.registry(), {str(self.root.resolve()): ["claude"]})
        self.assertIn("claude가 아직 설치돼 있어", out["projects"][0]["notes"][0])

    def test_all_delete_records_purge_and_home(self):
        self.install("claude")
        self.install("codex")
        self.ok(new_work(self.root, "t", tool="claude"))
        code, out = self.uninstall("--home", "--delete-records", root=False)  # 프로젝트가 남아 있으면 home은 거부
        self.assertEqual(code, 2)
        self.assertIn("아직 설치된 프로젝트", out["error"])
        self.assertTrue(self.home.exists())
        code, out = self.uninstall("--all-projects", "--delete-records", "--purge-backups", "--no-backup", "--home", root=False)
        self.assertEqual(code, 0, out)
        self.assertEqual(out["projects"][0]["root"], str(self.root.resolve()))
        self.assertEqual(self.names(self.root), [".claude", ".git", ".gitignore", "CLAUDE.md"])  # .worklog·AGENTS.md·.codex·.agents·백업 전부 제거
        self.assertEqual(self.names(self.root / ".claude"), ["settings.local.json"])
        self.assertEqual((self.root / "CLAUDE.md").read_text(), "# 기존 내용\n")
        self.assertEqual(out["projects"][0]["backups"], [])
        self.assertEqual(out["home"]["removed"], str(self.home))
        self.assertFalse(self.home.exists())
        self.assertTrue(any("rm -rf" in n for n in out["notes"]))  # clone은 스스로 지우지 않고 명령만 알려 준다

    def test_requires_records_choice_and_refuses_before_writing(self):
        self.install("claude")
        code, out = self.uninstall("--tool", "all")  # 터미널이 아니면 기록 처리를 정하라고 거부
        self.assertEqual(code, 2)
        self.assertIn("--keep-records 또는 --delete-records", out["projects"][0]["error"])
        (self.root / ".claude/settings.local.json").write_text("{broken")
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        code, out = self.uninstall("--tool", "all", "--delete-records")
        self.assertEqual(code, 2)
        self.assertIn("읽을 수 없습니다", out["projects"][0]["error"])
        self.assertEqual({p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}, before)  # 거부 전에 쓴 것 없음
        self.assertTrue(self.d.exists())

    def test_guide_only_block_is_deleted_and_middle_block_keeps_both_sides(self):
        (self.root / "CLAUDE.md").unlink()
        self.install("claude")
        self.assertEqual(self.uninstall("--tool", "all", "--keep-records")[0], 0)
        self.assertFalse((self.root / "CLAUDE.md").exists())  # 블록뿐이던 파일은 삭제(백업 1개)
        self.assertEqual(len(list(self.root.glob("CLAUDE.md.bak-worklog-*"))), 1)
        self.install("claude")
        text = (self.root / "CLAUDE.md").read_text()
        (self.root / "CLAUDE.md").write_text("# 위\n\n" + text + "\n# 아래\n")
        self.assertEqual(self.uninstall("--tool", "all", "--keep-records")[0], 0)
        self.assertEqual((self.root / "CLAUDE.md").read_text(), "# 위\n\n# 아래\n")


class UserScopeTest(Base):
    """2.21.0: install once per machine (--user); a folder is connected by its first new-work; NOT_CONNECTED elsewhere."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        (self.home / ".claude").mkdir(parents=True)
        self.wl_home = self.root / "wl_home"
        self.wl_home.mkdir()
        (self.wl_home / "config.json").write_text('{"update": "off"}')
        self.env = dict(clean_env(), HOME=str(self.home), WL_HOME=str(self.wl_home))
        self.other_hook = {"type": "command", "command": "echo other", "timeout": 5}
        self.settings0 = {"permissions": {"allow": ["Bash(ls)"]}, "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [self.other_hook]}]}}
        (self.home / ".claude/settings.json").write_text(json.dumps(self.settings0))
        self.proj = self.root / "proj"
        self.proj.mkdir()
        (self.proj / ".git").mkdir()

    def script(self, path, *argv):
        p = subprocess.run([sys.executable, "-B", str(path), *argv], capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL)
        self.assertIn(p.returncode, (0, 2), p.stderr)
        return p.returncode, json.loads(p.stdout)

    def install(self, *argv):
        return self.script(INST, *argv)

    def uninstall(self, *argv):
        return self.script(UNINST, *argv)

    def cmd(self, root, command, *extra, session="s1", tool="claude", payload=None):
        return run(root, command, payload, session=session, tool=tool, extra=extra, env=self.env)

    def user_manifest(self):
        return json.loads((self.wl_home / "install.json").read_text())

    def registry(self):
        try:
            return json.loads((self.wl_home / "installs.json").read_text())
        except FileNotFoundError:
            return None

    def tree(self, folder):
        return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}

    def test_user_install_config_failure_leaves_no_manifest(self):
        """2.25.0: config.json is written before the manifest, so a failed config write leaves no manifest entry (rollback
        covers the tool files only)."""
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "WL_HOME": str(self.wl_home)}):
            spec = importlib.util.spec_from_file_location("install_project_f11", INST)
            inst = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(inst)
            real = inst.wl.write_atomic
            def failing(path, text):
                if Path(path).name == "config.json":
                    raise OSError("디스크 가득 참")
                return real(path, text)
            out, code = io.StringIO(), 0
            argv = ["install_project.py", "--tool", "claude", "--user"]
            with mock.patch.object(inst.wl, "write_atomic", failing), mock.patch.object(sys, "argv", argv), mock.patch("sys.stdout", out):
                try:
                    inst.main()
                except SystemExit as e:
                    code = e.code
        self.assertEqual(code, 2, out.getvalue())
        self.assertIn("rolled_back", json.loads(out.getvalue()))
        self.assertFalse((self.wl_home / "install.json").exists())                  # 매니페스트가 남지 않는다
        self.assertEqual(json.loads((self.wl_home / "config.json").read_text()), {"update": "off"})
        self.assertFalse((self.home / ".claude/CLAUDE.md").exists())                # 도구 파일은 되돌렸다
        self.assertEqual(json.loads((self.home / ".claude/settings.json").read_text()), self.settings0)

    def test_user_install_claude_and_codex(self):
        before = self.tree(self.home)
        code, out = self.install("--tool", "claude", "--user", "--dry-run")
        self.assertEqual((code, out["scope"], out["dry_run"]), (0, "user", True))
        self.assertEqual(sorted(Path(c).name for c in out["changed"]), ["CLAUDE.md", "SKILL.md", "settings.json"])
        self.assertEqual(out["config"], {"path": str(self.wl_home / "config.json"), "auto": "on"})  # 2.25.0: auto 키가 없으면 on을 적는다(changed와 별도)
        self.assertEqual(self.tree(self.home), before)  # dry-run은 아무것도 안 쓴다
        self.assertFalse((self.wl_home / "install.json").exists())
        self.assertEqual(json.loads((self.wl_home / "config.json").read_text()), {"update": "off"})
        code, out = self.install("--tool", "claude", "--user")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads((self.wl_home / "config.json").read_text()), {"update": "off", "auto": "on"})  # 다른 키 유지
        guide = (self.home / ".claude/CLAUDE.md").read_text()
        self.assertEqual(guide.count("worklog-shared:begin"), 1)
        self.assertIn("| NOT_CONNECTED |", guide)  # 2.21.0 규칙 첫 줄
        self.assertIn("--tool claude", guide)
        settings = json.loads((self.home / ".claude/settings.json").read_text())
        self.assertEqual(settings["permissions"], self.settings0["permissions"])  # 남의 설정·Hook 유지, 새 그룹은 뒤에
        self.assertEqual(settings["hooks"]["SessionStart"][0], self.settings0["hooks"]["SessionStart"][0])
        self.assertEqual([len(settings["hooks"][e]) for e in ("SessionStart", "UserPromptSubmit", "Stop")], [2, 1, 1])
        self.assertIn(f"{WL} hook --tool claude", settings["hooks"]["SessionStart"][1]["hooks"][0]["command"].replace("'", ""))
        self.assertTrue((self.home / ".claude/skills/worklog/SKILL.md").exists())
        m = self.user_manifest()["claude"]
        self.assertEqual(m["rules_src_sha"], hashlib.sha256((WL.parents[1] / "adapters/rules.md").read_bytes()).hexdigest())
        self.assertEqual(m["version"], load_wl().VERSION)
        self.assertIsNone(self.registry())  # 사용자 범위 설치는 프로젝트를 등록하지 않는다
        self.assertFalse(any(p.name == ".worklog" for p in self.home.rglob(".worklog")))
        self.assertEqual(len(list((self.home / ".claude").glob("settings.json.bak-worklog-*"))), 1)
        after = self.tree(self.home)
        code, out = self.install("--tool", "claude", "--user")  # 두 번째 실행: 파일 불변(Hook 바이트 유지), 매니페스트만 다시 씀
        self.assertEqual((code, [Path(c).name for c in out["changed"]]), (0, ["install.json"]))
        self.assertNotIn("config", out)  # auto 키가 이미 있으면 그대로 둔다
        self.assertEqual(self.tree(self.home), after)
        code, out = self.install("--tool", "codex", "--user")
        self.assertEqual(code, 0, out)
        self.assertIn("worklog-shared:begin", (self.home / ".codex/AGENTS.md").read_text())
        self.assertEqual(len(json.loads((self.home / ".codex/hooks.json").read_text())["hooks"]["Stop"]), 1)
        self.assertTrue((self.home / ".agents/skills/worklog/SKILL.md").exists())
        self.assertEqual(sorted(self.user_manifest()), ["claude", "codex"])
        self.assertIn("/hooks", out["next"])
        code, out = self.install("--tool", "pi", "--user")  # 2.24.0: pi has a user-level install (block, extension, skill)
        self.assertEqual(code, 0, out)
        self.assertIn("worklog-shared:begin", (self.home / ".pi/agent/AGENTS.md").read_text())
        self.assertIn(json.dumps(str(WL)), (self.home / ".pi/agent/extensions/worklog.ts").read_text())
        self.assertTrue((self.home / ".pi/agent/skills/worklog/SKILL.md").exists())
        self.assertEqual(sorted(self.user_manifest()), ["claude", "codex", "pi"])
        p = subprocess.run([sys.executable, "-B", str(INST), "--tool", "claude", "--user", "--root", str(self.proj)], capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 2)  # --user와 --root는 배타
        p = subprocess.run([sys.executable, "-B", str(INST), "--tool", "claude", "--root", str(self.proj), "--migrate"], capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 2)  # --migrate는 --user와만
        code, out = self.install("--user")
        self.assertEqual(code, 2)
        self.assertIn("--user", out["error"])  # 도구를 묻는 거부에 --user 안내

    def test_not_connected_hook_and_commands(self):
        r, out = hook(self.proj, "hook", env=self.env)
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(ctx.startswith(f"[Worklog worklog/2 SessionStart | NOT_CONNECTED | root={self.proj.resolve()} | auto=on | git=yes] "), ctx)
        self.assertFalse((self.proj / ".worklog").exists())
        self.assertFalse((self.wl_home / "update.json").exists())  # 갱신 검사를 띄우지 않는다
        self.assertEqual(hook(self.proj, "turn-start", env=self.env), (0, ""))
        self.assertEqual(hook(self.proj, "stop-hook", env=self.env), (0, ""))
        r, out = self.cmd(self.proj, "show")
        self.assertEqual(r, 0)
        first, line = out.split("\n", 1)
        self.assertIn("연결되지 않은 폴더", first)
        self.assertEqual(line, ctx.replace("SessionStart | NOT_CONNECTED", "show | NOT_CONNECTED", 1))  # 2.26.0: Hook과 같은 안내(auto=on)
        (self.wl_home / "config.json").write_text('{"update": "off", "auto": "off"}')
        out = self.cmd(self.proj, "show")[1]
        (self.wl_home / "config.json").write_text('{"update": "off"}')
        self.assertIn("| auto=off | git=yes] ", out)
        self.assertIn('사용자가 "새 작업: <제목>"이라 하기 전까지', out)
        self.refused(self.cmd(self.proj, "use", "t", "--quote", "t 이어서"), "연결되지 않은 폴더")
        self.refused(self.cmd(self.proj, "on"), "연결되지 않은 폴더")
        self.refused(self.cmd(self.proj, "off", "--quote", "워크로그 꺼"), "연결되지 않은 폴더")
        self.assertEqual(self.ok(self.cmd(self.proj, "skip", "읽기 전용")), {"ok": True, "turn": 0})
        self.assertFalse((self.proj / ".worklog").exists())

    def test_new_work_connects(self):
        out = self.ok(self.cmd(self.proj, "new-work", "Habit Plan", "--quote", "새 작업: Habit Plan"))
        self.assertEqual((out["id"], out["connected"], out["connected_notes"]), ("habit-plan", True, []))
        self.assertEqual((self.proj / ".gitignore").read_text(), ".worklog/\n")  # git 프로젝트: 줄 추가(백업 없음)
        self.assertEqual(self.registry(), {str(self.proj.resolve()): ["claude"]})
        entry = json.loads((self.proj / ".worklog/install.json").read_text())["claude"]
        self.assertEqual((entry["scope"], entry["version"], "rules_src_sha" in entry), ("user", load_wl().VERSION, False))
        self.assertEqual(sorted(Path(c).name for c in out["connected_changed"]), [".gitignore", "install.json", "installs.json"])
        ctx = json.loads(hook(self.proj, "hook", env=self.env)[1])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("| PROVIDED |", ctx)  # 연결 뒤 같은 세션의 SessionStart는 현재 작업을 주입
        self.assertNotIn("connected", self.ok(self.cmd(self.proj, "new-work", "Second", "--quote", "새 작업: Second", "--force")))  # 이미 연결됨
        self.ok(self.cmd(self.proj, "save", payload={"type": "REQUEST", "summary": "x", "quote": "q"}))
        (self.proj / ".gitignore").write_text("/.worklog\nnode_modules/\n")  # 이미 무시 중이면 불변
        shutil.rmtree(self.proj / ".worklog")
        self.ok(self.cmd(self.proj, "new-work", "T", "--quote", "새 작업: T"))
        self.assertEqual((self.proj / ".gitignore").read_text(), "/.worklog\nnode_modules/\n")
        plain = self.root / "plain"  # git이 아니면 .gitignore 없음, 등록·매니페스트는 됨
        plain.mkdir()
        out = self.ok(self.cmd(plain, "new-work", "P", "--quote", "새 작업: P", tool="codex"))
        self.assertTrue(out["connected"] and not (plain / ".gitignore").exists())
        self.assertEqual(sorted(self.registry()), sorted([str(self.proj.resolve()), str(plain.resolve())]))
        self.assertEqual(json.loads((plain / ".worklog/install.json").read_text())["codex"]["scope"], "user")
        sub = self.proj / "sub"  # 상위에 작업이 있는 .worklog가 있으면 notice
        sub.mkdir()
        out = self.ok(self.cmd(sub, "new-work", "S", "--quote", "새 작업: S"))
        self.assertIn(f"상위 폴더 {self.proj.resolve()}에 Worklog", out["notice"])
        self.assertIn("사용자에게 확인", out["notice"])
        self.assertNotIn("warning", out)  # 연결한 세션: 연결 전 Hook은 기록을 남길 수 없으므로 미작동 경고 없음(M 시험 발견)
        self.assertEqual(out["hooks"], {"session_start": None, "turn_start": None, "stop": None})  # 2.26.0: 첫 연결 턴은 null
        self.assertNotIn("첫 연결 턴", out["notice"])  # new-work의 notice는 다른 작업 제약·상위 폴더 안내만(첫 연결 안내는 save·skip에)
        self.assertNotIn("warning", self.ok(self.cmd(sub, "skip", "x")))
        self.assertIn("warning", self.ok(self.cmd(sub, "skip", "x", session="other")))  # 연결하지 않은 다른 세션은 기존대로 경고
        wl_like = self.root / "wl_like"  # 작업 없는 .worklog(WL_HOME 같은 상태 폴더, 빈 연결)는 상위로 치지 않는다(M 시험 발견: ~/.worklog 오인)
        (wl_like / ".worklog").mkdir(parents=True)
        (wl_like / ".worklog/installs.json").write_text("{}")
        (wl_like / "deep").mkdir()
        self.assertNotIn("notice", self.ok(self.cmd(wl_like / "deep", "new-work", "D", "--quote", "새 작업: D")))
        broken = Path(tempfile.mkdtemp()) / "nothome"  # registry를 못 쓰면 연결은 되고 notes에 남는다
        broken.write_text("x")
        p2 = self.root / "p2"
        p2.mkdir()
        r, raw = run(p2, "new-work", session="s1", tool="claude", extra=["Q", "--quote", "새 작업: Q"], env=dict(self.env, WL_HOME=str(broken)))
        out = json.loads(raw)
        self.assertEqual((r, out["connected"]), (0, True))
        self.assertTrue(any("등록하지 못함" in n for n in out["connected_notes"]), out)
        self.assertTrue((p2 / ".worklog/index.json").exists())

    def test_install_report_by_scope(self):
        self.ok(self.cmd(self.proj, "new-work", "T", "--quote", "새 작업: T"))
        self.assertNotIn("warning_install", self.ok(self.cmd(self.proj, "skip", "x")))  # 전역 매니페스트 없음 → 경고 없음
        (self.wl_home / "install.json").write_text(json.dumps({"claude": {"version": "0.0.1", "rules_src_sha": "0" * 64, "installed_at": "x"}}))
        w = self.ok(self.cmd(self.proj, "skip", "x"))["warning_install"]
        self.assertIn("--user", w)  # 연결만 된 폴더(scope user)는 전역 사본과 비교하고 --user 재설치를 안내
        self.assertNotIn("--root", w)
        self.assertIn("[Worklog 사본 경고]", json.loads(hook(self.proj, "hook", env=self.env)[1])["hookSpecificOutput"]["additionalContext"])
        (self.proj / ".worklog/install.json").write_text(json.dumps({"claude": {"version": "0.0.2", "rules_src_sha": "1" * 64, "installed_at": "x"}}))
        w = self.ok(self.cmd(self.proj, "skip", "x"))["warning_install"]
        self.assertIn(f"--root {shlex.quote(str(self.proj.resolve()))}", w)  # 프로젝트 단위 설치는 그 사본과 비교
        self.assertIn("v0.0.2", w)
        (self.proj / ".worklog/install.json").unlink()
        self.assertIn("--user", self.ok(self.cmd(self.proj, "skip", "x"))["warning_install"])  # 항목 없음 → 전역과 비교

    def test_user_install_refuses_project_hooks_and_migrates(self):
        code, out = self.install("--tool", "claude", "--root", str(self.proj))
        self.assertEqual(code, 0, out)
        self.ok(self.cmd(self.proj, "new-work", "T", "--quote", "새 작업: T"))
        self.ok(self.cmd(self.proj, "save", payload={"type": "REQUEST", "summary": "x", "quote": "q"}))
        sess = session_file(self.proj)
        self.assertTrue(sess.exists())
        home_before = self.tree(self.home)
        code, out = self.install("--tool", "claude", "--user")
        self.assertEqual(code, 2)
        self.assertIn(str(self.proj.resolve()), out["error"])
        self.assertIn("--migrate", out["error"])
        self.assertEqual(self.tree(self.home), home_before)  # 거부는 아무것도 안 쓴다
        proj_before = self.tree(self.proj)
        code, out = self.install("--tool", "claude", "--user", "--migrate", "--dry-run")
        self.assertEqual((code, out["migrated"][0]["root"]), (0, str(self.proj.resolve())))
        self.assertEqual((self.tree(self.home), self.tree(self.proj)), (home_before, proj_before))
        code, out = self.install("--tool", "claude", "--user", "--migrate")
        self.assertEqual(code, 0, out)
        self.assertFalse((self.proj / "CLAUDE.md").exists())  # 블록뿐이던 파일은 삭제(백업 남음)
        self.assertEqual(len(list(self.proj.glob("CLAUDE.md.bak-worklog-*"))), 1)
        self.assertFalse((self.proj / ".claude/settings.local.json").exists())
        self.assertFalse((self.proj / ".claude/skills").exists())
        self.assertTrue(sess.exists())  # 진행 중 세션은 유지
        self.assertTrue((self.proj / ".worklog/works/t/events.jsonl").exists())
        self.assertEqual((self.proj / ".gitignore").read_text(), ".worklog/\n")
        entry = json.loads((self.proj / ".worklog/install.json").read_text())["claude"]
        self.assertEqual((entry["scope"], "rules_src_sha" in entry), ("user", False))
        self.assertEqual(self.registry(), {str(self.proj.resolve()): ["claude"]})  # 여전히 연결된 프로젝트
        self.assertIn("worklog-shared:begin", (self.home / ".claude/CLAUDE.md").read_text())
        self.assertIn("| PROVIDED |", json.loads(hook(self.proj, "hook", env=self.env)[1])["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("warning_install", self.ok(self.cmd(self.proj, "skip", "x")))
        code, out = self.install("--tool", "claude", "--user")  # 이제 프로젝트 Hook이 없으니 거부 없음
        self.assertEqual((code, out["migrated"]), (0, []))

    def test_uninstall_user(self):
        self.install("--tool", "claude", "--user")
        self.install("--tool", "codex", "--user")
        self.ok(self.cmd(self.proj, "new-work", "T", "--quote", "새 작업: T"))
        before = self.tree(self.home)
        p = subprocess.run([sys.executable, "-B", str(UNINST), "--user"], capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 2)  # --user에는 --tool이 필요
        code, out = self.uninstall("--user", "--tool", "claude", "--dry-run")
        self.assertEqual((code, out["user"]["dry_run"]), (0, True))
        self.assertEqual(self.tree(self.home), before)
        self.assertEqual(sorted(self.user_manifest()), ["claude", "codex"])
        code, out = self.uninstall("--user", "--tool", "claude")
        self.assertEqual(code, 0, out)
        self.assertFalse((self.home / ".claude/CLAUDE.md").exists())  # 블록뿐이던 파일은 삭제
        self.assertEqual(json.loads((self.home / ".claude/settings.json").read_text()), self.settings0)  # 남의 Hook·설정 복원
        self.assertFalse((self.home / ".claude/skills").exists())
        self.assertEqual(sorted(self.user_manifest()), ["codex"])
        self.assertIn("worklog-shared:begin", (self.home / ".codex/AGENTS.md").read_text())  # codex는 그대로
        self.assertTrue((self.proj / ".worklog/index.json").exists())  # 프로젝트 기록은 건드리지 않는다
        self.assertEqual(self.registry(), {str(self.proj.resolve()): ["claude"]})
        code, out = self.uninstall("--user", "--tool", "all", "--purge-backups")
        self.assertEqual(code, 0, out)
        self.assertFalse((self.home / ".codex/AGENTS.md").exists() or (self.home / ".codex/hooks.json").exists() or (self.home / ".agents").exists())
        self.assertEqual(len(list((self.home / ".codex").glob("AGENTS.md.bak-worklog-*"))), 1)  # 이번 제거의 백업(블록뿐이던 파일)
        self.assertFalse((self.wl_home / "install.json").exists())
        self.assertEqual(list((self.home / ".claude").glob("*.bak-worklog-*")), [])  # --purge-backups: 이전 설치·제거의 백업 삭제
        code, out = self.uninstall("--home")  # 연결된 프로젝트가 남아 있으면 home은 거부
        self.assertEqual(code, 2)
        self.assertIn("아직 설치된 프로젝트", out["error"])

    def test_connected_only_project_uninstall(self):
        self.ok(self.cmd(self.proj, "new-work", "T", "--quote", "새 작업: T"))
        self.ok(self.cmd(self.proj, "save", payload={"type": "REQUEST", "summary": "x", "quote": "q"}))
        code, out = self.uninstall("--root", str(self.proj), "--keep-records")
        self.assertEqual(code, 2)
        self.assertIn("설치됨: claude", out["projects"][0]["error"])  # 연결 항목만 있어도 "설치됨"
        code, out = self.uninstall("--root", str(self.proj), "--tool", "all", "--keep-records")
        self.assertEqual(code, 0, out)
        p = out["projects"][0]
        self.assertTrue(any("여전히 연결된 폴더" in n for n in p["notes"]), p)
        self.assertEqual((self.proj / ".gitignore").read_text(), ".worklog/\n")  # 기록을 남기면 줄도 남는다
        self.assertTrue((self.proj / ".worklog/works/t/events.jsonl").exists())
        self.assertFalse((self.proj / ".worklog/install.json").exists())
        self.assertIsNone(self.registry())
        ctx = json.loads(hook(self.proj, "hook", env=self.env)[1])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("| NO_CURRENT_WORK |", ctx)  # 여전히 연결됨(세션 파일은 지워져 현재 작업만 없음)
        self.ok(self.cmd(self.proj, "new-work", "U", "--quote", "새 작업: U", session="s2"))  # 이미 .worklog가 있어 재연결 없음
        self.assertFalse((self.proj / ".worklog/install.json").exists())
        code, out = self.uninstall("--root", str(self.proj), "--tool", "claude", "--delete-records")
        self.assertEqual(code, 0, out)
        self.assertFalse((self.proj / ".worklog").exists())
        self.assertFalse((self.proj / ".gitignore").exists())  # 줄뿐이던 파일은 삭제
        self.assertIn("| NOT_CONNECTED |", json.loads(hook(self.proj, "hook", env=self.env)[1])["hookSpecificOutput"]["additionalContext"])

    def test_update_reinstalls_user_scope(self):
        self.install("--tool", "claude", "--user")
        (self.home / ".claude/CLAUDE.md").write_text("# 사용자 글\n")  # 블록이 지워진 상태 → 재설치가 복원
        (self.proj / ".worklog").mkdir()
        (self.proj / ".worklog/install.json").write_text(json.dumps({"claude": {"version": "0", "connected_at": "x", "scope": "user"}}))
        with mock.patch.dict(os.environ, self.env):
            spec = importlib.util.spec_from_file_location("upd", WL.parents[1] / "tools" / "update.py")
            upd = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(upd)
            done, notes = upd.reinstall_user()
            self.assertEqual(done, ["claude"])
            self.assertEqual(notes, [])  # 2.34.0: 블록은 다시 썼지만 Hook은 그대로 → next 없음
            self.assertEqual(upd.reinstall(self.proj.resolve()), ([], []))  # scope user 항목은 프로젝트 재설치 대상이 아니다
        text = (self.home / ".claude/CLAUDE.md").read_text()
        self.assertTrue(text.startswith("# 사용자 글") and text.count("worklog-shared:begin") == 1)
        self.assertFalse((self.proj / "CLAUDE.md").exists())


class AgyPiTest(Base):
    """2.24.0: agy (Antigravity CLI) hooks.json payloads/outputs, Stop blocked once per turn without a tool flag, and the
    user-level installs of agy (own rule file, named hook, global skill) and pi (block, extension, skill)."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        (self.home / ".gemini" / "config").mkdir(parents=True)
        (self.home / ".pi" / "agent").mkdir(parents=True)
        self.wl_home = self.root / "wl_home"
        self.wl_home.mkdir()
        (self.wl_home / "config.json").write_text('{"update": "off"}')
        self.env = dict(clean_env(), HOME=str(self.home), WL_HOME=str(self.wl_home))
        self.other = {"SessionStart": [{"type": "command", "command": "echo other", "timeout": 5}]}
        (self.home / ".gemini/config/hooks.json").write_text(json.dumps({"herdr": self.other}, indent=1))

    def script(self, path, *argv):
        p = subprocess.run([sys.executable, "-B", str(path), *argv], capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL)
        self.assertIn(p.returncode, (0, 2), p.stderr)
        return p.returncode, json.loads(p.stdout)

    def agy(self, cmd, **event):
        """A hook as agy runs it: hooks.json payload (conversationId, workspacePaths), JSON on stdout."""
        raw = json.dumps({"conversationId": "c1", "workspacePaths": [str(self.root)], "modelName": "x", **event})
        p = subprocess.run([sys.executable, "-B", str(WL), cmd, "--tool", "agy"], input=raw, capture_output=True, text=True,
                           env=clean_env(), cwd=tempfile.gettempdir())
        return p.returncode, (json.loads(p.stdout) if p.stdout.strip() else None)

    def session(self):
        return json.loads(session_file(self.root, "agy_c1").read_text())

    def test_agy_hook_payloads_and_outputs(self):
        r, out = self.agy("hook")
        self.assertEqual(r, 0)
        self.assertIn("NOT_CONNECTED", out["injectSteps"][0]["systemMessage"]["systemMessage"])  # 미연결: injectSteps 형식의 한 줄
        self.assertFalse(session_file(self.root, "agy_c1").exists())
        self.assertEqual(self.agy("turn-start")[1], {})
        self.assertEqual(self.agy("stop-hook")[1], {})
        self.d.mkdir()
        run(self.root, "new-work", session="c1", tool="agy", extra=["t", "--quote", "새 작업"])
        r, out = self.agy("hook")
        text = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertTrue(text.startswith("[Worklog worklog/2 SessionStart | PROVIDED"), text)
        self.assertIn("SessionStart", self.session()["hooks_seen"])
        self.assertEqual(self.agy("turn-start", invocationNum=0)[1], {})
        self.assertEqual(self.session()["turn"], 1)
        self.assertEqual(self.agy("turn-start", invocationNum=1)[1], {})  # 같은 턴의 두 번째 모델 호출: 턴이 늘지 않는다
        self.assertEqual(self.session()["turn"], 1)
        r, out = self.agy("stop-hook", terminationReason="NO_TOOL_CALL")  # save 없음 → 차단(continue)
        self.assertEqual(out["decision"], "continue")
        self.assertIn("save", out["reason"])
        self.assertEqual(self.session()["blocked_turn"], 1)
        self.assertEqual(self.agy("stop-hook", terminationReason="NO_TOOL_CALL")[1], {})  # 같은 턴 두 번째 Stop: 통과, 턴 진행
        self.assertEqual(self.session()["turn"], 2)
        self.assertEqual(self.agy("stop-hook", terminationReason="USER_CANCELED")[1], {})  # 취소·오류 종료는 막지 않는다
        self.assertEqual(self.session()["turn"], 2)
        out = json.loads(run(self.root, "skip", session="c1", tool="agy", extra=["읽기"])[1])
        self.assertEqual(out["hooks"], {"session_start": True, "turn_start": True, "stop": True})
        self.assertNotIn("warning", out)

    def test_agy_auto_mode_tool_calls_do_not_advance_turn(self):
        """2.24.1 (premise corrected in 2.24.2: invocationNum does increase across tool calls; repeats come from a doubled hook):
        PreInvocations after the first one of a turn do not advance it; save/skip in that turn satisfies the Stop; a blocked turn
        is blocked once even though agy's re-entry starts turn+1."""
        self.d.mkdir()
        self.agy("hook")
        for _ in range(3):  # new-work, save, answer: three model calls, one turn
            self.agy("turn-start", invocationNum=0)
        self.assertEqual(self.session()["turn"], 1)
        run(self.root, "new-work", session="c1", tool="agy", extra=["t", "--quote", "새 작업"])
        self.agy("turn-start", invocationNum=0)  # the model call after the new-work tool result
        r, out = run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}, session="c1", tool="agy")
        self.assertEqual(r, 0, out)
        self.assertEqual(self.agy("stop-hook", terminationReason="NO_TOOL_CALL")[1], {})  # saved in this turn → pass
        self.assertEqual((self.session()["turn"], self.session()["in_turn"]), (2, False))
        self.agy("turn-start", invocationNum=0)  # next user turn
        self.agy("turn-start", invocationNum=0)  # a tool call inside it
        self.assertEqual(self.session()["turn"], 3)
        self.assertEqual(self.agy("stop-hook", terminationReason="NO_TOOL_CALL")[1]["decision"], "continue")  # nothing saved → blocked once
        self.agy("turn-start", invocationNum=0)  # re-entry starts turn 4
        self.assertEqual(self.agy("stop-hook", terminationReason="NO_TOOL_CALL")[1], {})  # still nothing saved → passes (blocked once), no loop
        self.assertEqual(self.session()["turn"], 5)

    def test_agy_duplicate_hook_registration_acts_once(self):
        """2.24.2: with the project .agents/hooks.json and ~/.gemini/config/hooks.json both carrying the worklog hook, agy runs every
        hook twice. The second delivery of the same event is a no-op: one injection, one turn, one Stop judgement (the 2.24.0
        loop: the first Stop passed and advanced the turn, the second blocked the new turn)."""
        self.d.mkdir()
        run(self.root, "new-work", session="c1", tool="agy", extra=["t", "--quote", "새 작업"])
        r, out = self.agy("hook")
        self.assertIn("injectSteps", out)
        self.assertEqual(self.agy("hook")[1], {})  # duplicate SessionStart before any turn
        for i in range(2):
            self.agy("turn-start", invocationNum=0, initialNumSteps=1)  # delivered twice
        self.assertEqual(self.session()["turn"], 1)
        run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}, session="c1", tool="agy")
        self.agy("turn-start", invocationNum=1, initialNumSteps=3)
        self.agy("turn-start", invocationNum=1, initialNumSteps=3)
        self.assertEqual(self.session()["turn"], 1)
        self.assertEqual(self.agy("stop-hook", executionNum=0, terminationReason="NO_TOOL_CALL")[1], {})  # saved → pass, turn 2
        self.assertEqual(self.agy("stop-hook", executionNum=0, terminationReason="NO_TOOL_CALL")[1], {})  # duplicate: no second judgement
        self.assertEqual((self.session()["turn"], self.session()["blocked_turn"]), (2, 0))
        self.agy("turn-start", invocationNum=0, initialNumSteps=1)  # next user turn, nothing saved
        self.agy("turn-start", invocationNum=0, initialNumSteps=1)
        self.assertEqual(self.agy("stop-hook", executionNum=1, terminationReason="NO_TOOL_CALL")[1]["decision"], "continue")  # blocked once
        self.assertEqual(self.agy("stop-hook", executionNum=1, terminationReason="NO_TOOL_CALL")[1], {})  # duplicate of the blocked Stop
        self.assertEqual(self.session()["blocked_turn"], 3)

    def test_claude_stop_blocks_once_without_flag(self):
        """2.24.0: a second Stop of the same turn passes even without stop_hook_active (pi's extension sends none)."""
        self.d.mkdir()
        run(self.root, "new-work", session="s1", tool="claude", extra=["t", "--quote", "새 작업"])
        hook(self.root, "turn-start")
        r, out = hook(self.root, "stop-hook")
        self.assertEqual(json.loads(out)["decision"], "block")
        r, out = hook(self.root, "stop-hook")
        self.assertEqual(out.strip(), "")
        self.assertEqual(json.loads(session_file(self.root).read_text())["turn"], 2)

    def test_user_install_agy_and_pi_and_uninstall(self):
        code, out = self.script(INST, "--tool", "agy", "--user", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(Path(c).name for c in out["changed"]), ["SKILL.md", "hooks.json", "worklog.md"])
        code, out = self.script(INST, "--tool", "agy", "--user")
        self.assertEqual(code, 0, out)
        rule = (self.home / ".gemini/config/rules/worklog.md").read_text()
        self.assertTrue(rule.startswith("---\ntrigger: always_on\n---\n<!-- worklog-shared:begin -->"), rule[:80])
        self.assertIn("--tool agy", rule)
        hooks = json.loads((self.home / ".gemini/config/hooks.json").read_text())
        self.assertEqual(hooks["herdr"], self.other)  # 다른 이름의 훅은 그대로
        self.assertEqual(sorted(hooks["worklog"]), ["PreInvocation", "SessionStart", "Stop"])
        self.assertTrue(hooks["worklog"]["Stop"][0]["command"].endswith("stop-hook --tool agy"))
        skill = (self.home / ".gemini/config/skills/worklog/SKILL.md").read_text()
        self.assertIn("--tool agy` — 프로젝트 루트에서 실행한다.\n규칙은 CLAUDE.md/AGENTS.md(agy는 rules/worklog.md)의 Worklog 블록을 따른다.", skill)
        self.assertNotIn("save 입력 형식", skill)                                                 # 2.29.0 U25: 규칙 사본 없음
        self.assertEqual(len(list((self.home / ".gemini/config").glob("hooks.json.bak-worklog-*"))), 1)
        code, out = self.script(INST, "--tool", "agy", "--user")  # 재실행: 매니페스트만
        self.assertEqual([Path(c).name for c in out["changed"]], ["install.json"])
        code, out = self.script(INST, "--tool", "pi", "--user")
        self.assertEqual(code, 0, out)
        ext = (self.home / ".pi/agent/extensions/worklog.ts").read_text()
        self.assertIn(f"const WL = {json.dumps(str(WL))};", ext)
        self.assertIn("agent_before_settle", ext)
        self.assertIn("entries: [...earlier, {", ext)                                            # 2.29.0 U24: 앞 확장의 항목 보존
        self.assertNotIn("save 입력 형식", (self.home / ".pi/agent/skills/worklog/SKILL.md").read_text())
        manifest = json.loads((self.wl_home / "install.json").read_text())
        self.assertEqual(sorted(manifest), ["agy", "pi"])
        code, out = self.script(UNINST, "--user", "--tool", "agy")
        self.assertEqual(code, 0, out)
        self.assertFalse((self.home / ".gemini/config/rules/worklog.md").exists())
        self.assertEqual(json.loads((self.home / ".gemini/config/hooks.json").read_text()), {"herdr": self.other})
        self.assertFalse((self.home / ".gemini/config/skills").exists())
        self.assertEqual(sorted(json.loads((self.wl_home / "install.json").read_text())), ["pi"])
        code, out = self.script(UNINST, "--user", "--tool", "pi")
        self.assertEqual(code, 0, out)
        self.assertFalse((self.home / ".pi/agent/extensions/worklog.ts").exists())
        self.assertFalse((self.home / ".pi/agent/AGENTS.md").exists())  # 블록뿐이던 파일은 삭제
        self.assertFalse((self.wl_home / "install.json").exists())

    def test_project_install_agy_has_no_skill_and_does_not_shadow_codex(self):
        proj = self.root / "proj"
        proj.mkdir()
        code, out = self.script(INST, "--tool", "agy", "--root", str(proj))
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(Path(c).name for c in out["changed"]), [".worklog", "hooks.json", "install.json", "worklog.md"])
        self.assertTrue((proj / ".worklog").is_dir() and (proj / ".agents/hooks.json").exists())
        self.assertTrue((proj / ".agents/rules/worklog.md").read_text().startswith("---\ntrigger: always_on\n---\n"))
        self.assertFalse((proj / ".agents/skills").exists() or (proj / "AGENTS.md").exists())
        code, out = self.script(INST, "--tool", "codex", "--root", str(proj))
        self.assertEqual(code, 0, out)
        self.assertIn("--tool codex", (proj / ".agents/skills/worklog/SKILL.md").read_text())
        code, out = self.script(UNINST, "--root", str(proj), "--tool", "codex", "--keep-records")
        self.assertEqual(code, 0, out)
        self.assertIn("agy가 아직 설치돼 있어", out["projects"][0]["notes"][0])
        self.assertTrue((proj / ".agents/hooks.json").exists() and (proj / ".agents/rules/worklog.md").exists())  # agy의 훅·규칙 파일은 남는다
        self.assertFalse((proj / "AGENTS.md").exists())  # codex의 블록뿐이던 AGENTS.md는 사라진다
        code, out = self.script(UNINST, "--root", str(proj), "--tool", "agy", "--keep-records", "--no-backup")
        self.assertEqual(code, 0, out)
        self.assertFalse((proj / ".agents").exists(), sorted(str(q) for q in proj.rglob(".agents/**/*")))  # 규칙 파일·훅·빈 폴더 모두 정리


class UninstallRoundTripTest(Base):
    """제거 게이트(2026-10-20 추가 지시): 사용자 수준·프로젝트 수준 × 네 도구를 임시 HOME·임시 프로젝트에 설치했다가 제거한다.
    ① .worklog/ 원장·세션 파일 불변(--user 제거는 연결된 프로젝트를 건드리지 않고, 프로젝트 제거 --keep-records는 기록을 남긴다)
    ② 설치 전과 제거 뒤 파일 트리 동일(빈 폴더 prune, --purge-backups --no-backup) ③ 미리 넣어 둔 다른 훅(hooks.json의 herdr 키·
    settings의 다른 그룹)과 블록 밖 본문 불변 ④ --dry-run 삭제·수정 목록 = 설치기가 만든 파일 집합."""
    OTHER = {"type": "command", "command": "echo other", "timeout": 5}

    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()  # 설치기·제거기는 경로를 resolve해 적는다(/var → /private/var)
        self.home = self.root / "home"
        self.wl_home = self.root / "wl_home"
        self.wl_home.mkdir()
        (self.wl_home / "config.json").write_text('{"update": "off"}')
        self.env = dict(clean_env(), HOME=str(self.home), WL_HOME=str(self.wl_home))
        # 이 기기에 있을 법한 사용자 설정: 다른 훅(herdr)과 블록 밖 본문
        for d in (".claude", ".codex", ".gemini/config", ".pi/agent"):
            (self.home / d).mkdir(parents=True)
        (self.home / ".claude/CLAUDE.md").write_text("# 내 지침\n")
        (self.home / ".claude/settings.json").write_text(json.dumps(
            {"permissions": {"allow": ["Bash(ls)"]}, "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [self.OTHER]}]}}, indent=2) + "\n")
        (self.home / ".codex/AGENTS.md").write_text("# codex 지침\n")
        (self.home / ".codex/hooks.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [self.OTHER]}]}}, indent=2) + "\n")
        (self.home / ".gemini/config/hooks.json").write_text(json.dumps({"herdr": {"SessionStart": [self.OTHER]}}, indent=1))
        (self.home / ".pi/agent/AGENTS.md").write_text("# pi 지침\n")

    def script(self, path, *argv):
        p = subprocess.run([sys.executable, "-B", str(path), *argv], capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL)
        self.assertIn(p.returncode, (0, 2), p.stderr)
        return p.returncode, json.loads(p.stdout)

    @staticmethod
    def tree(base):
        """{상대 경로: "dir" | 내용 sha | JSON 정규형} — 빈 폴더까지 비교한다."""
        out = {}
        for p in base.rglob("*"):
            rel = str(p.relative_to(base))
            if p.is_dir():
                out[rel] = "dir"
            elif p.suffix == ".json":  # 훅·설정 JSON은 설치기·제거기가 indent 2로 다시 쓴다: 내용(의미)만 비교한다
                out[rel] = json.dumps(json.loads(p.read_text()), sort_keys=True)
            else:
                out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        return out

    @staticmethod
    def norm(paths, worklog=None):
        """비교용 경로 집합: rmtree의 끝 '/'를 떼고, .worklog/ 안의 파일은 폴더 하나로 친다(설치기는 .worklog와 install.json을 따로 적고,
        제거기는 .worklog/ 하나로 지운다)."""
        out = set()
        for p in paths:
            p = p.rstrip("/")
            if worklog and p.startswith(str(worklog) + "/"):
                p = str(worklog)
            out.add(p)
        return out

    def test_uninstall_round_trip_user_and_project_four_tools(self):
        # ── 사용자 수준 ───────────────────────────────────────────────────────────────
        before = self.tree(self.home)
        made = set()
        for tool in ("claude", "codex", "agy", "pi"):
            code, out = self.script(INST, "--tool", tool, "--user")
            self.assertEqual(code, 0, out)
            made |= set(out["changed"])
        self.assertIn(str(self.wl_home / "install.json"), made)
        # 연결된 프로젝트: 원장·세션 파일이 있는 .worklog/ (--user 제거는 건드리지 않는다)
        proj_u = self.root / "proj_u"
        proj_u.mkdir()
        r, raw = run(proj_u, "new-work", session="s1", tool="claude", extra=["Habit", "--quote", "새 작업: Habit"], env=self.env)
        self.assertEqual(r, 0, raw)
        (proj_u / ".worklog/project.md").write_text("- [P1] 본문\n")
        self.assertTrue((proj_u / ".worklog/sessions/claude_s1.json").exists())
        ledger_u = self.tree(proj_u / ".worklog")
        code, out = self.script(UNINST, "--user", "--tool", "all", "--no-backup", "--dry-run")  # ④ 삭제·수정 목록 = 설치 파일 집합
        self.assertEqual(code, 0, out)
        self.assertEqual(self.norm(out["user"]["removed"] + out["user"]["changed"]), self.norm(made), out["user"])
        self.assertTrue(all(str(proj_u) not in p for p in out["user"]["removed"] + out["user"]["changed"]))  # .worklog/ 원장은 대상에 없다
        self.assertEqual(self.tree(self.home), self.tree(self.home) | {})  # dry-run은 아무것도 바꾸지 않았다(아래 실제 제거와 대조)
        code, out = self.script(UNINST, "--user", "--tool", "all", "--no-backup", "--purge-backups")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.tree(self.home), before, "② 설치 전과 제거 뒤 사용자 폴더 트리 동일")  # ③ 다른 훅·블록 밖 본문 불변도 여기에 포함
        self.assertEqual(json.loads((self.home / ".gemini/config/hooks.json").read_text()), {"herdr": {"SessionStart": [self.OTHER]}})
        self.assertEqual(self.tree(proj_u / ".worklog"), ledger_u, "① 연결된 프로젝트의 원장·세션 파일 불변")
        self.assertFalse((self.wl_home / "install.json").exists())
        self.assertIn(str(proj_u), (self.wl_home / "installs.json").read_text())  # 연결 등록은 남는다(문서대로: 프로젝트는 그대로)
        r, raw = run(proj_u, "show", session="s2", tool="claude", env=self.env)
        self.assertEqual(r, 0, raw)
        self.assertNotIn("연결되지 않은 폴더", raw)  # 기록이 남은 폴더는 여전히 연결 상태
        # ── 프로젝트 수준 ─────────────────────────────────────────────────────────────
        proj = self.root / "proj"
        for d in (".git", ".claude", ".codex", ".agents"):
            (proj / d).mkdir(parents=True)
        (proj / "CLAUDE.md").write_text("# 프로젝트 지침\n")
        (proj / "AGENTS.md").write_text("# 프로젝트 agents\n")
        (proj / ".gitignore").write_text("node_modules/\n")
        (proj / ".claude/settings.local.json").write_text(json.dumps({"hooks": {"SessionStart": [{"matcher": "startup", "hooks": [self.OTHER]}]}}, indent=2) + "\n")
        (proj / ".codex/hooks.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [self.OTHER]}]}}, indent=2) + "\n")
        (proj / ".agents/hooks.json").write_text(json.dumps({"herdr": {"SessionStart": [self.OTHER]}}, indent=1))
        before = self.tree(proj)
        made = set()
        for tool in ("claude", "codex", "agy", "pi"):
            code, out = self.script(INST, "--tool", tool, "--root", str(proj))
            self.assertEqual(code, 0, out)
            made |= set(out["changed"])
        self.assertEqual(sorted(json.loads((proj / ".worklog/install.json").read_text())), ["agy", "claude", "codex", "pi"])
        r, raw = run(proj, "new-work", session="s1", tool="claude", extra=["Habit", "--quote", "새 작업: Habit"], env=self.env)
        self.assertEqual(r, 0, raw)
        (proj / ".worklog/project.md").write_text("- [P1] 본문\n")
        records = {k: v for k, v in self.tree(proj / ".worklog").items() if k.split("/")[0] in ("works", "index.json", "project.md")}
        worklog = proj / ".worklog"
        code, out = self.script(UNINST, "--root", str(proj), "--tool", "all", "--keep-records", "--no-backup", "--dry-run")
        self.assertEqual(code, 0, out)
        listed = out["projects"][0]["removed"] + out["projects"][0]["changed"]
        self.assertFalse([p for p in listed if any(p.startswith(str(worklog / n)) for n in ("works", "index.json", "project.md"))], listed)  # 원장은 대상에 없다
        self.assertIn(str(worklog / "sessions") + "/", out["projects"][0]["removed"])  # 마지막 도구가 가면 세션 파일은 상태로서 지워진다(문서대로)
        code, out = self.script(UNINST, "--root", str(proj), "--tool", "all", "--delete-records", "--no-backup", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.norm(out["projects"][0]["removed"] + out["projects"][0]["changed"], worklog), self.norm(made, worklog), out["projects"][0])  # ④
        code, out = self.script(UNINST, "--root", str(proj), "--tool", "all", "--keep-records", "--no-backup", "--purge-backups")
        self.assertEqual(code, 0, out)
        self.assertEqual({k: v for k, v in self.tree(worklog).items() if k.split("/")[0] in ("works", "index.json", "project.md")}, records, "① 기록 불변")
        self.assertFalse((worklog / "sessions").exists() or (worklog / "install.json").exists())
        self.assertEqual(json.loads((proj / ".agents/hooks.json").read_text()), {"herdr": {"SessionStart": [self.OTHER]}})  # ③
        self.assertEqual((proj / "AGENTS.md").read_text(), "# 프로젝트 agents\n")
        self.assertEqual((proj / "CLAUDE.md").read_text(), "# 프로젝트 지침\n")
        self.assertIn(".worklog/", (proj / ".gitignore").read_text())  # 기록이 남는 동안 .gitignore 줄도 남는다
        r, raw = run(proj, "show", session="s2", tool="claude", env=self.env)
        self.assertNotIn("연결되지 않은 폴더", raw)  # 기록이 남은 폴더는 여전히 연결 상태(사용자 수준 Hook이 기록)
        code, out = self.script(UNINST, "--root", str(proj), "--tool", "all", "--delete-records", "--no-backup", "--purge-backups")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.tree(proj), before, "② 기록까지 지우면 설치 전 트리와 동일")
        r, raw = run(proj, "show", session="s3", tool="claude", env=self.env)
        self.assertIn("연결되지 않은 폴더", raw)  # 기록이 가면 NOT_CONNECTED로 돌아간다
        self.assertNotIn(str(proj), json.loads((self.wl_home / "installs.json").read_text()))  # registry에서 빠진다(proj_u만 남음)


class AutoConnectTest(Base):
    """2.25.0 (PLAN-auto-connect §7 U층): 루트 후보, NOT_CONNECTED 헤더, auto 설정, FORK, Hook 중복 키, 같은 턴 new-work 거부,
    reassign·rename, 규칙 블록 1단계 축소."""
    # 2.24.2 adapters/rules.md 2~17행(규칙 16항목)의 sha256 앞 16자리. 3행(NOT_CONNECTED)·6행(현재 작업 없음)은 2.25.0에서 교체
    RULES_2_24_2 = {2: "6f4cbb6931ca7278", 3: "9415f22b28ed4f08", 4: "2e10507d74e79527", 5: "86b9cf7f20f0afbd", 6: "570ad4f7baee2e95",
                    7: "22fc65f3ab7e8b9e", 8: "2308274279d90633", 9: "eeab50635b48198f", 10: "3385bef279bf3858", 11: "dcc8129b563ce938",
                    12: "a5865adb6b96621d", 13: "9f29b4a6c8ecf04e", 14: "6838a8a38ec8acf4", 15: "eff8a02e99ac056d", 16: "7486ca233ae3ffa5",
                    17: "349c6f0508465c04"}
    REPLACED = {3, 6, 9, 12, 13, 16}  # 2.27.0: 9 (U11) 결정 이유 한 구절, 13 (U12 C) 산출물 누락 처리, 16 (U14) 하위 사건 채택 문장
    # 2.30.0: 12 출처 꼬리표 [사용자]/[모델] → [U]/[M] (U28 §2)

    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.d = self.root / ".worklog"
        self.wl = load_wl()

    def home(self, **config):
        h = Path(tempfile.mkdtemp())
        (h / "config.json").write_text(json.dumps(dict({"update": "off"}, **config)))
        return {"WL_HOME": str(h)}

    def mk(self, *parts, git=False, records=False, worktree=False):
        p = self.root.joinpath(*parts)
        p.mkdir(parents=True, exist_ok=True)
        if git:
            (p / ".git").mkdir()
        if worktree:
            (p / ".git").write_text("gitdir: /elsewhere\n")
        if records:
            (p / ".worklog").mkdir()
            (p / ".worklog/index.json").write_text('{"format": "worklog/2", "works": {}}')
        return p

    def plain(self, cwd, *argv, session="s1", tool="claude", payload=None, env=None):
        """A command as the model runs it: no --root, cwd = the session folder."""
        e = dict(clean_env(), WL_TOOL=tool, WL_SESSION_ID=session, **(env or {}))
        p = subprocess.run([sys.executable, "-B", str(WL), *argv], input=json.dumps(payload) if payload else "",
                           capture_output=True, text=True, env=e, cwd=str(cwd))
        return p.returncode, p.stdout

    def state(self, wid):
        return json.loads((self.d / "works" / wid / "state.json").read_text())

    def events(self, wid):
        return [json.loads(x) for x in (self.d / "works" / wid / "events.jsonl").read_text().splitlines()]

    # --- 루트 후보 (§6-2) ---
    def test_candidate_root_cases(self):
        info = lambda *parts: self.wl.root_info(self.root.joinpath(*parts))
        r = self.mk("g", git=True)
        self.mk("g", "a", "b")
        self.assertEqual(info("g")["root"], r)                                  # git 루트에서 연 세션
        self.assertEqual((info("g", "a", "b")["root"], info("g", "a", "b")["git"]), (r, r))  # 하위 폴더: 기록이 없으면 git 루트
        self.mk("g", "a", records=True)
        self.assertEqual(info("g", "a", "b")["root"], r / "a")                  # 가장 가까운 상위 .worklog/index.json
        self.mk("g", records=True)
        self.assertEqual(info("g", "a", "b")["root"], r / "a")                  # 중첩: 가까운 쪽이 이긴다
        n = self.mk("n", "c")
        self.mk("n", records=True)
        self.assertEqual((info("n", "c")["root"], info("n", "c")["git"]), (n, None))  # git 아님: cwd, 상위 탐색 없음
        x = self.mk("x", records=True)
        y = self.mk("x", "y", git=True)
        self.mk("x", "y", "z")
        i = info("x", "y", "z")
        self.assertEqual((i["root"], i["outside"]), (y, x))                    # git 경계 밖 기록은 합류하지 않고 알림만
        w = self.mk("g", "wt", worktree=True)
        self.mk("g", "wt", "s")
        self.assertEqual(info("g", "wt", "s")["root"], w)                       # worktree: .git 파일이 있는 폴더
        c = self.mk("g", "conn")
        (c / ".worklog").mkdir()
        self.assertEqual(info("g", "conn")["root"], c)                          # cwd가 연결돼 있으면 cwd(2.21.0 그대로)
        h = self.mk("h", git=True)
        self.mk("h", "home", records=True)
        self.mk("h", "home", "s")
        with mock.patch.object(self.wl, "WL_HOME", h / "home" / ".worklog"):
            self.assertEqual(info("h", "home", "s")["root"], h)               # 상위 탐색은 WL_HOME을 고르지 않는다
            bare = self.mk("bare")
            (bare / ".worklog").mkdir()
            with mock.patch.object(self.wl, "WL_HOME", bare / ".worklog"):
                self.assertFalse(self.wl.connected_here(bare))                 # 기록 없는 WL_HOME(~/.worklog)은 연결이 아니다

    def test_not_connected_header_fields(self):
        g = self.mk("g", git=True)
        sub = self.mk("g", "sub")
        ctx = json.loads(hook(sub, "hook")[1])["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(ctx.startswith(f"[Worklog worklog/2 SessionStart | NOT_CONNECTED | root={g} | auto=on | git=yes] "), ctx)
        self.assertIn(f"root는 세션 폴더 {sub}가 아니라 git 최상위 폴더다.", ctx)
        self.assertEqual(ctx.count("\n"), 1)
        x = self.mk("x", records=True)
        y = self.mk("x", "y", git=True)
        ctx = json.loads(hook(y, "hook")[1])["hookSpecificOutput"]["additionalContext"]
        self.assertIn(f"상위 폴더 {x}의 Worklog 기록은 git 경계 밖이라 쓰지 않는다", ctx)
        self.assertNotIn("세션 폴더", ctx)
        ctx = json.loads(hook(sub, "hook", env=self.home(auto="off"))[1])["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(ctx.startswith(f"[Worklog worklog/2 SessionStart | NOT_CONNECTED | root={g} | auto=off | git=yes] "), ctx)
        self.assertIn('사용자가 "새 작업: <제목>"이라 하기 전까지 Worklog 절차(작업 지정 질문·save·skip·show)를 적용하지 않는다.', ctx)  # 옛 동작
        self.assertNotIn("new-work", ctx)
        for cmd in ("turn-start", "stop-hook"):
            self.assertEqual(hook(sub, cmd), (0, ""))
        self.assertFalse((g / ".worklog").exists() or (sub / ".worklog").exists())  # 세션을 열기만 해서는 아무것도 만들지 않는다

    def test_subfolder_session_joins_git_root(self):
        g = self.mk("g", git=True)
        sub = self.mk("g", "sub")
        out = self.ok(self.plain(sub, "new-work", "구조 설명", "--quote", "이 코드 구조 설명해 줘"))  # --root 없이: 후보 루트
        self.assertTrue(out["connected"])
        self.assertTrue((g / ".worklog/index.json").is_file())
        self.assertFalse((sub / ".worklog").exists())                          # 하위에 새로 만들지 않는다
        self.assertIn(".worklog/", (g / ".gitignore").read_text())
        ctx = json.loads(hook(sub, "hook")[1])["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(ctx.startswith(f"[Worklog worklog/2 SessionStart | PROVIDED | root={g}]"), ctx)
        hook(sub, "turn-start")
        self.assertEqual(json.loads((g / ".worklog/sessions/claude_s1.json").read_text())["turn"], 1)
        self.assertEqual(json.loads(hook(sub, "stop-hook")[1])["decision"], "block")  # 상위 프로젝트 기록으로 판정
        self.ok(self.plain(sub, "save", payload={"type": "REQUEST", "summary": "[auto] 제목 자동: 구조 설명", "quote": "이 코드 구조 설명해 줘"}))
        self.assertEqual(len(self.events_at(g, out["id"])), 1)
        explicit = self.mk("other")
        self.ok(run(explicit, "new-work", tool="claude", extra=["t", "--quote", "q"]))  # --root가 있으면 그대로
        self.assertTrue((explicit / ".worklog/index.json").is_file())

    def events_at(self, root, wid):
        return (root / ".worklog/works" / wid / "events.jsonl").read_text().splitlines()

    def test_wl_home_is_never_auto_connected(self):
        """F01 (2.25.0): ~ whose .worklog is WL_HOME without index.json is not connected, for the hooks and the commands, even
        with auto=on and even as the git top level of a subfolder. An explicit new-work there still makes ~ a project and
        leaves WL_HOME/install.json (the user-level manifest) alone."""
        h = self.mk("home")
        wlh = h / ".worklog"
        wlh.mkdir()
        (wlh / "config.json").write_text('{"update": "off"}')                      # auto 키 없음 = on
        (wlh / "install.json").write_text('{"codex": {"version": "2.25.0", "rules_src_sha": "x"}}')
        env = {"HOME": str(h), "WL_HOME": str(wlh)}
        tree = lambda: {str(p.relative_to(wlh)): p.read_bytes() for p in wlh.rglob("*") if p.is_file()}
        before = tree()
        def quiet(cwd):
            ctx = json.loads(hook(cwd, "hook", env=env)[1])["hookSpecificOutput"]["additionalContext"]
            self.assertTrue(ctx.startswith(f"[Worklog worklog/2 SessionStart | NOT_CONNECTED | root={h} | auto=on | "), ctx)
            self.assertIn("홈 폴더는 자동 연결하지 않는다.", ctx)
            self.assertNotIn("new-work", ctx)
            for cmd in ("turn-start", "stop-hook"):
                self.assertEqual(hook(cwd, cmd, env=env), (0, ""))
        quiet(h)
        self.assertIn("연결되지 않은 폴더", self.plain(h, "show", env=env)[1])
        self.assertEqual(self.ok(self.plain(h, "skip", "x", env=env))["turn"], 0)
        self.refused(self.plain(h, "use", "t", "--quote", "q", env=env), "연결되지 않은")
        self.assertEqual(self.plain(h, "save", payload={"type": "CHECKPOINT", "summary": "x"}, env=env)[0], 2)
        (h / ".git").mkdir()                                                       # git 최상위가 ~인 하위 폴더
        quiet(self.mk("home", "sub"))
        self.assertEqual(tree(), before)                                           # sessions·.lock·install.json 모두 그대로
        out = self.ok(self.plain(h, "new-work", "홈 작업", "--quote", "새 작업: 홈 작업", env=env))  # 명시 new-work: 홈을 프로젝트로
        self.assertTrue(out["connected"])
        self.assertEqual((wlh / "install.json").read_bytes(), before["install.json"])  # 사용자 매니페스트는 건드리지 않는다
        self.assertNotIn(str(wlh / "install.json"), out["connected_changed"])
        for cwd in (h, h / "sub"):                                                 # index가 있으면 기존대로 연결된다
            ctx = json.loads(hook(cwd, "hook", session="s2", env=env)[1])["hookSpecificOutput"]["additionalContext"]
            self.assertTrue(ctx.startswith(f"[Worklog worklog/2 SessionStart | NO_CURRENT_WORK | root={h}]"), ctx)

    def test_hook_explicit_root_wins(self):
        """F02 (2.25.0): a hook run with --root uses that folder, not the event's cwd (the installed hooks carry no --root)."""
        a, b = self.mk("a"), self.mk("b")
        self.ok(run(a, "new-work", tool="claude", extra=["A", "--quote", "q"]))
        self.ok(run(b, "new-work", tool="claude", extra=["B", "--quote", "q"]))
        ctx = json.loads(hook(b, "hook", session="x1", extra=["--root", str(a)])[1])["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(ctx.startswith(f"[Worklog worklog/2 SessionStart | NO_CURRENT_WORK | root={a}]"), ctx)
        self.assertEqual(hook(b, "turn-start", session="x1", extra=["--root", str(a)]), (0, ""))
        res = json.loads(hook(b, "stop-hook", session="x1", extra=["--root", str(a)])[1])
        self.assertEqual(res["decision"], "block")
        self.assertIn(f"--root {a}", res["reason"])
        self.assertEqual(json.loads(session_file(a, "claude_x1").read_text())["turn"], 1)
        self.assertFalse(session_file(b, "claude_x1").exists())
        hook(b, "hook", session="x2")                                              # --root 없음: 이벤트 cwd
        self.assertTrue(session_file(b, "claude_x2").exists())
        self.assertFalse(session_file(a, "claude_x2").exists())

    def test_new_work_unwritable_folder(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores permissions")
        ro = self.mk("ro")
        ro.chmod(0o555)
        try:
            r, out = run(ro, "new-work", tool="claude", extra=["t", "--quote", "q"])
        finally:
            ro.chmod(0o755)
        self.assertEqual(r, 2, out)
        res = json.loads(out)
        self.assertEqual(res["ok"], False)
        self.assertIn("PermissionError", res["error"])
        self.assertFalse((ro / ".worklog").exists())
        self.assertEqual(hook(ro, "stop-hook"), (0, ""))                       # 미연결: Stop은 막지 않는다

    def test_off_wins_and_auto_off_keeps_connected_projects(self):
        self.ok(new_work(self.root, "t", tool="claude"))
        self.ok(run(self.root, "off", tool="claude", extra=["--quote", "워크로그 꺼"]))
        self.assertIn("| OFF |", self.ctx())                                  # 프로젝트 off > 사용자 auto
        self.ok(run(self.root, "on", tool="claude"))
        self.assertIn("| PROVIDED |", self.ctx(env=self.home(auto="off")))    # auto=off는 미연결 폴더에만 영향
        (self.d / "index.json").write_text('{"format": "worklog/2", "works": {}}')
        self.assertIn("사용자에게 작업을 지정받을 때까지 저장하지 않는다.", self.ctx(session="z", env=self.home(auto="off")))  # 빈 목록 + auto=off: 옛 안내
        self.assertIn("기존 작업이 없다.", self.ctx(session="y"))

    def test_fork_header_and_separate_session(self):
        self.ok(new_work(self.root, "t", tool="claude"))
        parent = session_file(self.root).read_bytes()
        ctx = self.ctx(session="f1", source="fork")
        self.assertTrue(ctx.startswith(f"[Worklog worklog/2 SessionStart | NO_CURRENT_WORK | root={self.root} | FORK]\n"), ctx)
        self.assertIsNone(json.loads(session_file(self.root, "claude_f1").read_text())["current_work"])
        self.assertEqual(session_file(self.root).read_bytes(), parent)         # 본 세션 파일은 그대로
        self.assertNotIn("FORK", self.ctx(session="f2", source="startup"))
        bare = self.mk("bare")
        ctx = json.loads(hook(bare, "hook", source="fork")[1])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("| auto=on | git=no | FORK] ", ctx)

    def test_second_new_work_in_one_turn(self):
        self.ok(new_work(self.root, "A", tool="claude", force=False))
        self.refused(new_work(self.root, "B", tool="claude", force=False), "이미 new-work로 작업 a를")  # 2.26.0: 첫 연결 턴(turn 0)도 거부
        self.assertEqual(sorted(self.index()["works"]), ["a"])
        hook(self.root, "turn-start")
        self.ok(new_work(self.root, "C", tool="claude", force=False))
        self.refused(new_work(self.root, "D", tool="claude", force=False), "--force")  # 같은 턴 두 번째
        self.assertNotIn("d", self.index()["works"])
        out = self.ok(run(self.root, "new-work", tool="claude", extra=["D", "--quote", "q", "--force"]))
        self.assertEqual(out["id"], "d")
        self.assertEqual(hook(self.root, "stop-hook"), (0, ""))                # 선택한 턴: 통과
        hook(self.root, "turn-start")
        self.ok(new_work(self.root, "E", tool="claude", force=False))          # 다음 턴은 다시 된다
        self.ok(new_work(self.root, "F", tool="other", session="s2", force=False))  # 다른 세션은 따로 센다

    def call(self, fn, args, **patches):
        """An in-process command with module attributes patched (failure injection); (exit code, parsed JSON or None)."""
        buf, code = io.StringIO(), 0
        with mock.patch("sys.stdout", buf), contextlib.ExitStack() as stack:
            for name, value in patches.items():
                stack.enter_context(mock.patch.object(self.wl, name, value))
            try:
                fn(Namespace(**args))
            except SystemExit as e:
                code = e.code
        return code, (json.loads(buf.getvalue()) if buf.getvalue().strip() else None)

    def failing(self, name, when):
        """self.wl.<name> that raises OSError on the calls `when` picks (call number, args, kwargs → bool), else runs."""
        real, n = getattr(self.wl, name), [0]
        def fn(*a, **kw):
            n[0] += 1
            if when(n[0], a, kw):
                raise OSError(f"{name} 실패(시험)")
            return real(*a, **kw)
        return fn

    def test_new_work_retry_after_partial_failure(self):
        """F04 (나): the session marker (new_work_turn, new_work_id) is written before index.json. A retry after a failed session
        write is refused and names the work; a retry after a failed index write makes the same id, not "<id>-2"."""
        args = dict(arg="T", quote="새 작업: T", root=str(self.root), tool="codex", session="s1", force=False)
        with self.assertRaises(OSError):  # index 뒤 세션 쓰기(current_work) 실패: 작업은 index에 있다
            self.call(self.wl.cmd_new_work, args, update_session=self.failing("update_session", lambda n, a, kw: "current_work" in kw))
        self.assertEqual(list(self.index()["works"]), ["t"])
        self.refused(new_work(self.root, "T", force=False), "use t --quote")  # 재시도: 새 id를 만들지 않고 그 작업을 알려 준다
        self.assertEqual(list(self.index()["works"]), ["t"])
        other = self.mk("other")
        args["root"] = str(other)
        with self.assertRaises(OSError):  # 표식 뒤 index 쓰기 실패: 작업은 아직 없다
            self.call(self.wl.cmd_new_work, args, write_index=self.failing("write_index", lambda n, a, kw: n == 1))
        self.assertFalse((other / ".worklog/index.json").exists())
        self.assertEqual(json.loads(session_file(other, "codex_s1").read_text())["new_work_id"], "t")
        sf = session_file(other, "codex_s1")
        bad = dict(json.loads(sf.read_text()), new_work_id=7, new_work_turn="x")  # 이상한 값은 없는 것으로 읽고 손상으로 보지 않는다
        sf.write_text(json.dumps(bad))
        loaded = self.wl.load_session(other / ".worklog", "codex", "s1")
        self.assertEqual((loaded["new_work_id"], loaded["new_work_turn"], loaded["current_work"]), (None, None, None))
        sf.write_text(json.dumps(dict(bad, new_work_id="t", new_work_turn=0)))
        out = self.ok(new_work(other, "T", force=False))                        # 같은 턴 재시도는 통과하고 같은 id
        self.assertEqual((out["id"], sorted(json.loads((other / ".worklog/index.json").read_text())["works"])), ("t", ["t"]))
        self.assertEqual(self.ok(run(other, "verify", extra=["--all"]))["ok"], True)

    def test_first_connection_turn_hooks_null(self):
        """D48: in the turn that connected the folder no hook has had a session file yet: hooks are null (unknown) with a notice."""
        out = self.ok(run(self.root, "new-work", tool="claude", extra=["t", "--quote", "q"]))
        self.assertEqual(out["hooks"], {"session_start": None, "turn_start": None, "stop": None})
        self.assertNotIn("notice", out)                                         # new-work의 notice는 제약 확인 신호라 쓰지 않는다
        res = self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}, tool="claude"))
        self.assertEqual(res["hooks"], {"session_start": None, "turn_start": None, "stop": None})
        self.assertEqual(res["notice"], self.wl.FIRST_CONNECT_NOTICE)
        self.assertNotIn("warning", res)
        hook(self.root, "turn-start")                                           # 다음 턴: Hook이 세션 파일에 기록
        res = self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "y"}, tool="claude"))
        self.assertEqual(res["hooks"], {"session_start": False, "turn_start": True, "stop": False})
        self.assertNotIn("notice", res)

    def test_home_project_install_report_is_user_scope(self):
        """The home folder as a project: its store is WL_HOME, whose install.json is the user-level manifest, so a stale copy is
        reported as a --user reinstall (2.25.0 read it as a project manifest and said --root <home>)."""
        h = self.mk("home2")
        wlh = h / ".worklog"
        wlh.mkdir()
        (wlh / "config.json").write_text('{"update": "off"}')
        (wlh / "install.json").write_text(json.dumps({"codex": {"version": "2.25.0", "rules_src_sha": "0" * 64}}))
        env = {"HOME": str(h), "WL_HOME": str(wlh)}
        self.ok(self.plain(h, "new-work", "홈", "--quote", "새 작업: 홈", tool="codex", env=env))
        w = self.ok(self.plain(h, "skip", "x", tool="codex", env=env))["warning_install"]
        self.assertIn("--user", w)
        self.assertNotIn("--root", w)

    def test_installer_root_next_matches_auto(self):
        """--root: the next step says what auto=on really does (the first request worth recording creates the work)."""
        def install(*extra, env=None):
            p = subprocess.run([sys.executable, "-B", str(INST), "--tool", "claude", "--root", str(self.root), *extra],
                               capture_output=True, text=True, env=dict(clean_env(), **(env or {})))
            self.assertEqual(p.returncode, 0, p.stdout)
            return json.loads(p.stdout)["next"]
        nxt = install("--dry-run")
        self.assertIn("첫 기록 대상 요청", nxt)
        self.assertIn("auto=on", nxt)
        self.assertIn("만들지 않았습니다", install("--dry-run", "--no-worklog-dir"))
        self.assertIn("`새 작업: <제목>`으로 작업을 만드세요", install("--dry-run", env=self.home(auto="off")))

    # --- Hook 중복 키 ---
    def test_duplicate_sessionstart_and_prompt(self):
        self.ok(new_work(self.root, "t", tool="claude"))
        self.assertIn("| PROVIDED |", self.ctx(source="startup"))
        self.assertEqual(hook(self.root, "hook", source="startup"), (0, ""))   # 같은 source가 5초 안에 다시: 무동작
        self.assertIn("| PROVIDED |", self.ctx(source="resume"))               # 다른 source는 새 SessionStart
        self.assertIn("| PROVIDED |", self.ctx())                              # source 없는 이벤트는 키가 없다(지금처럼)
        turn = lambda: json.loads(session_file(self.root).read_text())["turn"]
        for kw, want in (({"turn_id": "t1"}, 1), ({"turn_id": "t1"}, 1), ({"turn_id": "t2"}, 2),
                         ({"prompt_id": "p1"}, 3), ({"prompt_id": "p1"}, 3), ({}, 4), ({}, 5)):
            self.assertEqual(hook(self.root, "turn-start", **kw), (0, ""))
            self.assertEqual(turn(), want, kw)
        self.assertEqual(json.loads(session_file(self.root).read_text())["hook_keys"]["UserPromptSubmit"], "p1")

    def test_sessionstart_after_a_turn_is_injected_again(self):
        """F03: the same source within 5 s is a duplicate only when no turn happened in between (turn, UserPromptSubmit, Stop)."""
        self.ok(new_work(self.root, "t", tool="claude"))
        self.assertIn("| PROVIDED |", self.ctx(source="resume"))
        hook(self.root, "turn-start")                                           # 사이에 프롬프트
        self.assertIn("| PROVIDED |", self.ctx(source="resume"))                # 5초 안이라도 정상 재개: 다시 주입
        self.assertEqual(hook(self.root, "hook", source="resume"), (0, ""))   # 그 직후 중복은 무동작
        hook(self.root, "stop-hook")                                            # 사이에 Stop(차단)
        self.assertIn("| PROVIDED |", self.ctx(source="resume"))
        self.assertEqual(hook(self.root, "hook", source="resume"), (0, ""))

    def test_duplicate_stop(self):
        """A Stop that started before the session's previous Stop finished, at the turn that Stop left, is the same Stop run by a
        second registration (claude·codex run hooks in parallel). STARTED is set by hand here; sequential Stops keep 2.16.0."""
        self.ok(new_work(self.root, "t", tool="claude"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}, tool="claude"))
        hook(self.root, "turn-start")
        wl = self.wl
        def stop(started, **event):
            buf = io.StringIO()
            with mock.patch.object(wl, "STARTED", started), mock.patch("sys.stdin", io.StringIO(json.dumps(dict(cwd=str(self.root), session_id="s1", **event)))), \
                    mock.patch("sys.stdout", buf):
                wl.cmd_stop_hook(Namespace(tool="claude", root=str(self.root), session=None))
            return buf.getvalue()
        sess = lambda: json.loads(session_file(self.root).read_text())
        self.assertEqual(json.loads(stop(time.time()))["decision"], "block")
        self.assertEqual((stop(0.0), sess()["turn"], sess()["blocked_turn"]), ("", 1, 1))     # 중복: 차단을 풀지 않는다
        self.assertEqual(stop(time.time(), stop_hook_active=True), "")
        self.assertEqual(sess()["turn"], 2)                                                     # 한 번 막힌 뒤 Stop: 통과, 턴 진행
        self.assertEqual((stop(0.0, stop_hook_active=True), sess()["turn"]), ("", 2))           # 그 중복은 턴을 또 넘기지 않는다
        self.assertEqual(json.loads(stop(time.time()))["decision"], "block")                    # 차례로 온 다음 Stop은 판정(2.16.0)
        self.assertEqual(json.loads(hook(self.root, "stop-hook", stop_hook_active=True)[1] or "{}"), {})

    # --- reassign · rename (§4-5) ---
    def two_works(self):
        self.ok(new_work(self.root, "A"))
        self.ok(new_work(self.root, "B"))
        self.used(use(self.root, "b"), "b")
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "b1", "quote": "b 요청", "decisions": [{"text": "b 고유 결정"}]}))
        self.used(use(self.root, "a"), "a")
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "a1", "quote": "3장까지, 게시 금지", "decisions": [{"text": "3장까지"}],
                                        "constraints": ["게시 금지"]}))
        (self.root / "note.md").write_text("3장까지 표로 정리한다.")
        self.ok(run(self.root, "save", {"type": "D_USER", "summary": "a2", "quote": "표로", "decisions": [{"text": "표로 정리", "source": "model"}],
                                        "artifacts": [{"path": "note.md"}], "check": {"D1": "'3장까지 표로'", "D2": "'표로 정리한다'", "C1": "미반영: 게시 안 함"}}))
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "a3", "constraints": ["외부 공유 금지"]}))

    def test_reassign_moves_decisions_and_constraints(self):
        self.two_works()
        before = (self.d / "works/a/events.jsonl").read_bytes()
        out = self.ok(run(self.root, "reassign", extra=["a", "b", "--events", "E0001-E0002", "--quote", "그거 B 작업이야"]))
        self.assertEqual((out["misfiled"], out["refiled"], out["current_work"]), ("E0004", "E0002", "b"))
        self.assertEqual(out["moved"], {"decisions": ["D1", "D2"], "constraints": ["C1"], "artifacts": ["note.md"]})
        a, b = self.state("a"), self.state("b")
        self.assertEqual(a["decisions"], [])                                                    # 잘못된 작업의 현황에서 사라진다
        self.assertEqual([c["text"] for c in a["constraints"]], ["외부 공유 금지"])               # 범위 밖 사건의 제약은 그대로
        self.assertEqual([(x["id"], x["text"], x["source"]) for x in b["decisions"]],
                         [("D1", "b 고유 결정", "user"), ("D2", "3장까지", "user"), ("D3", "표로 정리", "model")])  # 새 id, 출처 유지
        self.assertEqual([(x["id"], x["text"], x["source"]) for x in b["constraints"]], [("C1", "게시 금지", "user")])
        self.assertEqual([x["path"] for x in b["artifacts"]], ["note.md"])
        self.assertTrue((self.d / "works/a/events.jsonl").read_bytes().startswith(before))      # 원본 사건은 그대로
        ea, eb = self.events("a")[-1], self.events("b")[-1]
        self.assertEqual((ea["type"], ea["summary"], ea["quote"]), ("CORRECTION", "[misfiled → b] E0001-E0002", "그거 B 작업이야"))
        self.assertIn({"kind": "refiled_to", "work": "b", "id": "E0002"}, ea["refs"])
        self.assertEqual([r["id"] for r in ea["refs"] if r["kind"] == "misfiled"], ["E0001", "E0002"])
        self.assertEqual(eb["summary"], "[refiled ← a] E0001-E0002")
        self.assertEqual([r["kind"] for r in eb["refs"]], ["refiled_from", "refiled_from"])     # 2.26.0: 맞는 작업이 먼저, a의 기존 사건만 가리킨다
        self.assertIn({"kind": "refiled_from", "work": "a", "id": "E0001", "quote": "3장까지, 게시 금지"}, eb["refs"])
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["ok"], True)
        self.assertIn("[M]", (self.d / "works/b/state.md").read_text())
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "b 이어감"}))           # 현재 작업 b, 읽은 것으로 침
        self.refused(run(self.root, "reassign", extra=["a", "b", "--events", "E0001-E0002", "--quote", "다시"]), "이미 옮겼습니다")
        self.refused(run(self.root, "reassign", extra=["a", "b", "--events", "E0009", "--quote", "q"]), "작업에 없는 사건")
        self.refused(run(self.root, "reassign", extra=["a", "b", "--events", "E0001"]), "사용자 원문")
        self.refused(run(self.root, "reassign", extra=["a", "a", "--events", "E0001", "--quote", "q"]), "같습니다")

    def test_reassign_refused_after_refiled_elsewhere(self):
        """An event already refiled a → b is not refiled again a → c (that would leave an empty correction pair)."""
        self.two_works()
        self.ok(run(self.root, "reassign", extra=["a", "b", "--events", "E0001-E0002", "--quote", "B야"]))
        self.ok(new_work(self.root, "C"))
        a_before = (self.d / "works/a/events.jsonl").read_bytes()
        self.refused(run(self.root, "reassign", extra=["a", "c", "--events", "E0002", "--quote", "아니 C야"]), "이미 b로 옮긴 사건입니다: E0002")
        self.refused(run(self.root, "reassign", extra=["a", "c", "--events", "E0002-E0003", "--quote", "C야"]), "show --work b")
        self.assertEqual((self.d / "works/a/events.jsonl").read_bytes(), a_before)
        self.assertFalse((self.d / "works/c/events.jsonl").exists() and (self.d / "works/c/events.jsonl").read_text())
        out = self.ok(run(self.root, "reassign", extra=["a", "c", "--events", "E0003", "--quote", "그건 C야"]))  # 안 옮긴 사건은 된다
        self.assertEqual(out["moved"]["constraints"], ["C2"])
        self.refused(run(self.root, "reassign", extra=["a", "b", "--events", "E0001-E0002", "--quote", "다시"]), "이미 옮겼습니다")  # 같은 쪽: 기존 동작

    def reassign(self, events="E0001", quote="B야", wrong="a", right="b", **patches):
        return self.call(self.wl.cmd_reassign, dict(arg=wrong, arg2=right, events=events, quote=quote, root=str(self.root),
                                                    tool="codex", session="s1"), **patches)

    def test_reassign_partial_then_retry(self):
        """F05: the right work's write fails before its append, another session writes to it, the same command again: a's
        refiled_to names the id the refiled event really got (2.25.0 kept a predicted id)."""
        self.two_works()
        code, res = self.reassign(commit=self.failing("commit", lambda n, a, kw: n == 1))
        self.assertEqual(code, 2)
        self.assertEqual((res["ok"], res["partial"], res["done"], res["refiled"], res["misfiled"]), (False, True, [], None, None))
        self.assertIn("같은 reassign 명령", res["next"])
        self.assertEqual((len(self.events("a")), len(self.events("b"))), (3, 1))  # 아무 쪽에도 쓰지 않았다
        run(self.root, "show", session="s2", extra=["--work", "b"])
        self.ok(run(self.root, "save", {"work": "b", "type": "CHECKPOINT", "summary": "다른 세션의 b 기록"}, session="s2"))
        out = self.ok(run(self.root, "reassign", extra=["a", "b", "--events", "E0001", "--quote", "B야"]))
        self.assertEqual((out["refiled"], out["misfiled"]), ("E0003", "E0004"))
        self.assertNotIn("resumed", out)
        self.assertIn({"kind": "refiled_to", "work": "b", "id": "E0003"}, self.events("a")[-1]["refs"])
        self.assertEqual(self.events("b")[2]["summary"], "[refiled ← a] E0001")
        self.assertEqual(self.state("a")["decisions"][0]["text"], "표로 정리")                  # E0001의 D1만 빠졌다
        self.assertEqual([x["text"] for x in self.state("b")["decisions"]], ["b 고유 결정", "3장까지"])
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["ok"], True)

    def test_reassign_resumes_missing_steps(self):
        """F06: a failure after the right work's append (projection), and a failure of the last session write: each run reports
        the steps on disk (done) and the same command does only the missing ones; the ledgers get one event each."""
        self.two_works()
        code, res = self.reassign(project=self.failing("project", lambda n, a, kw: n == 1))   # b 원장은 썼고 투영에서 실패
        self.assertEqual((code, res["partial"], res["done"], res["refiled"], res["misfiled"]), (2, True, ["refiled"], "E0002", None))
        self.assertEqual(self.state("b")["seq"], 1)                                                # 투영은 옛 상태
        out = self.ok(run(self.root, "reassign", extra=["a", "b", "--events", "E0001", "--quote", "B야"]))
        self.assertEqual((out["refiled"], out["misfiled"], out["resumed"], out["current_work"]), ("E0002", "E0004", ["refiled"], "b"))
        self.assertIn({"kind": "refiled_to", "work": "b", "id": "E0002"}, self.events("a")[-1]["refs"])
        self.assertEqual((self.state("b")["seq"], self.index()["works"]["b"]["last_seq"]), (2, 2))  # b 투영·index 복구
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["ok"], True)
        self.refused(run(self.root, "reassign", extra=["a", "b", "--events", "E0001", "--quote", "B야"]), "이미 옮겼습니다")
        code, res = self.reassign(events="E0003", update_session=self.failing("update_session", lambda n, a, kw: "current_work" in kw))
        self.assertEqual((code, res["done"]), (2, ["refiled", "refiled_state", "misfiled", "misfiled_state"]))
        out = self.ok(run(self.root, "reassign", extra=["a", "b", "--events", "E0003", "--quote", "B야"]))
        self.assertEqual(out["resumed"], ["refiled", "refiled_state", "misfiled", "misfiled_state"])
        self.assertEqual(([e["type"] for e in self.events("a")].count("CORRECTION"), [e["type"] for e in self.events("b")].count("CORRECTION")), (2, 2))
        self.assertEqual(json.loads((self.d / "sessions/codex_s1.json").read_text())["current_work"], "b")
        self.refused(run(self.root, "reassign", extra=["a", "b", "--events", "E0003", "--quote", "B야"]), "이미 옮겼습니다")

    def test_reassign_refuses_refiled_elsewhere_before_misfiled_mark(self):
        """A run that stopped after writing the right work (no misfiled mark in a yet) still blocks refiling those events to a
        third work: the refusal reads every work's refiled_from refs."""
        self.two_works()
        self.ok(new_work(self.root, "C"))
        code, res = self.reassign(commit=self.failing("commit", lambda n, a, kw: n == 2))   # b는 끝, a 쓰기에서 실패
        self.assertEqual((code, res["done"]), (2, ["refiled", "refiled_state"]))
        a_before = (self.d / "works/a/events.jsonl").read_bytes()
        self.refused(run(self.root, "reassign", extra=["a", "c", "--events", "E0001", "--quote", "아니 C야"]), "이미 b로 옮긴 사건입니다: E0001(b E0002)")
        self.assertEqual((self.d / "works/a/events.jsonl").read_bytes(), a_before)
        self.assertFalse((self.d / "works/c/events.jsonl").exists())
        out = self.ok(run(self.root, "reassign", extra=["a", "b", "--events", "E0001", "--quote", "B야"]))  # 같은 쪽은 이어서 끝낸다
        self.assertEqual((out["misfiled"], out["refiled"], out["resumed"]), ("E0004", "E0002", ["refiled", "refiled_state"]))

    def test_reassign_keeps_user_source_over_same_model_text(self):
        """F07: same text in the right work — same source: skipped; incoming user over existing model: the model item is removed
        and the text added as user (upgraded); incoming model over existing user: skipped."""
        self.ok(new_work(self.root, "A"))
        self.ok(new_work(self.root, "B"))
        self.used(use(self.root, "b"), "b")
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "b1", "decisions": [{"text": "3장까지"}],
                                        "constraints": ["게시 금지", "외부 공유 금지"]}))                     # b의 [모델] 항목
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "b2", "quote": "표로", "decisions": [{"text": "표로 정리"}]}))  # b의 [사용자]
        self.used(use(self.root, "a"), "a")
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "a1", "quote": "3장까지, 게시 금지", "decisions": [{"text": "3장까지"}],
                                        "constraints": ["게시 금지"]}))                                       # a의 [사용자]
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "a2", "decisions": [{"text": "표로 정리"}],
                                        "constraints": ["외부 공유 금지"]}))                                  # a의 [모델]
        out = self.ok(run(self.root, "reassign", extra=["a", "b", "--events", "E0001-E0002", "--quote", "B 작업이야"]))
        self.assertEqual(sorted(out["upgraded"]), ["3장까지", "게시 금지"])
        self.assertEqual(sorted(out["already_there"]), ["외부 공유 금지", "표로 정리"])
        b = self.state("b")
        self.assertEqual(sorted((x["text"], x["source"]) for x in b["decisions"]), [("3장까지", "user"), ("표로 정리", "user")])
        self.assertEqual(sorted((x["text"], x["source"]) for x in b["constraints"]), [("게시 금지", "user"), ("외부 공유 금지", "model")])
        changes = self.events("b")[-1]["changes"]
        self.assertEqual((list(changes["decisions_remove"]), list(changes["constraints_remove"])), (["D1"], ["C1"]))
        self.assertEqual([c["text"] for c in self.state("a")["constraints"]], [])
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["ok"], True)

    def test_reassign_corrects_a_2_25_0_predicted_ref(self):
        """F05 remainder: a 2.25.0 partial run left a's [misfiled → b] naming a predicted b id; another session wrote that id in b.
        2.26.0 writes the refiled event and one more CORRECTION in a that names the real id (corrected_ref), the ledger lines stay."""
        self.two_works()
        wl, d = self.wl, self.d
        with wl.locked(d):                                                          # 2.25.0이 남긴 partial: a만 기록, 예측 번호 b:E0002
            index = wl.index_or_new(d)
            events, prev = wl.read_events(wl.work_dir(d, "a"))
            refs = [{"kind": "misfiled", "id": "E0001"}, {"kind": "refiled_to", "work": "b", "id": "E0002"}]
            changes = {"decisions_remove": {"D1": "b로 옮김(reassign)"}, "constraints_remove": {"C1": "b로 옮김(reassign)"}}
            ev = dict(wl.new_event(events, prev, "CORRECTION", "codex", "s1", "[misfiled → b] E0001", "B야", refs, changes), core="2.25.0")
            wl.commit(d, index, "a", ev)
        run(self.root, "show", session="s2", extra=["--work", "b"])
        self.ok(run(self.root, "save", {"work": "b", "type": "CHECKPOINT", "summary": "다른 세션이 b:E0002를 씀"}, session="s2"))
        before = (self.d / "works/a/events.jsonl").read_bytes()
        out = self.ok(run(self.root, "reassign", extra=["a", "b", "--events", "E0001", "--quote", "B야"]))
        self.assertEqual((out["refiled"], out["misfiled"], out["corrected_ref"], out["ref_correction"]), ("E0003", "E0004", True, "E0005"))
        self.assertTrue((self.d / "works/a/events.jsonl").read_bytes().startswith(before))   # 원장 불변, 정정 사건만 추가
        fix = self.events("a")[-1]
        self.assertEqual((fix["type"], fix["summary"], fix["changes"]), ("CORRECTION", "[misfiled → b] 대상 정정 E0004", {}))
        self.assertEqual(fix["refs"], [{"kind": "corrects", "id": "E0004"}, {"kind": "refiled_to", "work": "b", "id": "E0003"}])
        self.assertIn({"kind": "correction", "work": "a", "id": "E0004"}, self.events("b")[2]["refs"])
        self.assertEqual([x["text"] for x in self.state("b")["decisions"]], ["b 고유 결정", "3장까지"])
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["ok"], True)
        self.refused(run(self.root, "reassign", extra=["a", "b", "--events", "E0001", "--quote", "B야"]), "이미 옮겼습니다")

    def test_reassign_session_step_needs_current_work(self):
        """F06 remainder: reading b (show --work b) does not finish the session step; current_work must be b. After a finished run,
        a work the user selects later is kept: the re-run is refused and current_work is not taken back."""
        sess = lambda: json.loads((self.d / "sessions/codex_s1.json").read_text())
        self.two_works()                                                            # 재현 A: b 투영 실패 → show --work b → 재실행
        self.assertEqual(self.reassign(project=self.failing("project", lambda n, a, kw: n == 1))[1]["done"], ["refiled"])
        run(self.root, "show", extra=["--work", "b"])
        out = self.ok(run(self.root, "reassign", extra=["a", "b", "--events", "E0001", "--quote", "B야"]))
        self.assertEqual((out["current_work"], sess()["current_work"]), ("b", "b"))
        self.assertNotIn("session", out["resumed"])
        code, res = self.reassign(events="E0003", update_session=self.failing("update_session", lambda n, a, kw: "current_work" in kw))
        self.assertEqual(code, 2)                                                   # 재현 B: 마지막 세션 쓰기 실패 → show → 재실행
        self.used(use(self.root, "a", quote="a 보자"), "a")
        run(self.root, "show", extra=["--work", "b"])
        out = self.ok(run(self.root, "reassign", extra=["a", "b", "--events", "E0003", "--quote", "B야"]))
        self.assertEqual(sess()["current_work"], "b")
        self.assertIn("misfiled_state", out["resumed"])
        self.used(use(self.root, "a", quote="이제 a 작업"), "a")                   # 끝난 뒤 사용자가 다른 작업을 고름
        self.refused(run(self.root, "reassign", extra=["a", "b", "--events", "E0003", "--quote", "B야"]), "이미 옮겼습니다")
        self.assertEqual(sess()["current_work"], "a")                              # 되돌리지 않는다

    def test_reassign_selection_user_source_wins(self):
        """F07 remainder: the moved decisions hold the same text as model and as user (a replaces): b gets it once, as user, in
        either order."""
        for first, second in (("D_AGENT", "D_USER"), ("D_USER", "D_AGENT")):
            root = Path(tempfile.mkdtemp())
            self.ok(new_work(root, "A"))
            self.ok(new_work(root, "B"))
            self.used(use(root, "a"), "a")
            self.ok(run(root, "save", {"type": first, "summary": "one", "quote": "q", "decisions": [{"text": "same"}, {"text": "different"}]}))
            self.ok(run(root, "save", {"type": second, "summary": "two", "quote": "q", "decisions": [{"text": "same", "replaces": "D2"}]}))
            out = self.ok(run(root, "reassign", extra=["a", "b", "--events", "E0001-E0002", "--quote", "B"]))
            b = json.loads((root / ".worklog/works/b/state.json").read_text())
            self.assertEqual([(x["text"], x["source"]) for x in b["decisions"]], [("same", "user")], first)
            self.assertNotIn("already_there", out)
            self.assertEqual(json.loads((root / ".worklog/works/a/state.json").read_text())["decisions"], [])

    def test_reassign_refuses_when_another_ledger_is_unreadable(self):
        """N02: a ledger that cannot be read is not an empty history: the refusal names that work and writes nothing."""
        self.two_works()
        self.ok(new_work(self.root, "C"))
        self.assertEqual(self.reassign(commit=self.failing("commit", lambda n, a, kw: n == 2))[1]["done"], ["refiled", "refiled_state"])
        with open(self.d / "works/b/events.jsonl", "a") as f:
            f.write("BROKEN\n")
        a_before = (self.d / "works/a/events.jsonl").read_bytes()
        self.refused(run(self.root, "reassign", extra=["a", "c", "--events", "E0001", "--quote", "C"]), "작업 b의 원장을 읽을 수 없어")
        self.assertEqual((self.d / "works/a/events.jsonl").read_bytes(), a_before)
        self.assertFalse((self.d / "works/c/events.jsonl").exists())

    def test_not_connected_refusals_and_empty_show(self):
        """D61: use·rename·reassign·on·off refuse with show's NOT_CONNECTED text; show with no works gives the SessionStart text."""
        bare = self.mk("bare")
        for argv, event in ((["use", "t", "--quote", "q"], "use"), (["rename", "t", "x", "--quote", "q"], "rename"),
                            (["reassign", "a", "b", "--events", "E0001", "--quote", "q"], "reassign"), (["on"], "on"),
                            (["off", "--quote", "q"], "off")):
            err = json.loads(self.plain(bare, *argv)[1])["error"]
            self.assertTrue(err.startswith(f"Worklog에 연결되지 않은 폴더입니다({bare}에 .worklog 없음).\n[Worklog worklog/2 {event} | NOT_CONNECTED | "
                                           f"root={bare} | auto=on | git=no] "), err)
            self.assertIn("new-work", err)
        empty = self.mk("empty", records=True)
        self.assertIn(self.wl.EMPTY_GUIDE, self.plain(empty, "show")[1])
        self.assertIn(self.wl.NO_WORK_GUIDE, self.plain(empty, "show", env=self.home(auto="off"))[1])

    def test_rename_title_only(self):
        self.ok(new_work(self.root, "Habit"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "decisions": [{"text": "7분"}]}))
        before = (self.d / "works/habit/events.jsonl").read_bytes()
        out = self.ok(run(self.root, "rename", extra=["habit", "습관 계획", "--quote", "제목은 습관 계획으로"]))
        self.assertEqual((out["work"], out["title"], out["old_title"], out["saved"]), ("habit", "습관 계획", "Habit", "E0002"))
        self.assertEqual(self.index()["works"]["habit"]["title"], "습관 계획")
        self.assertEqual(sorted(self.index()["works"]), ["habit"])                              # id 그대로
        self.assertTrue((self.d / "works/habit/events.jsonl").read_bytes().startswith(before))  # 해시 체인: 앞 줄 불변
        last = self.events("habit")[-1]
        self.assertEqual((last["type"], last["summary"], last["changes"]), ("CHANGE", "제목 변경: Habit → 습관 계획", {}))
        self.assertIn("habit · 습관 계획", (self.d / "works/habit/state.md").read_text())
        self.assertEqual([d["text"] for d in self.state("habit")["decisions"]], ["7분"])
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["ok"], True)
        self.refused(run(self.root, "rename", extra=["habit", "습관 계획", "--quote", "q"]), "이미")
        self.refused(run(self.root, "rename", extra=["habit", "새 제목"]), "사용자 원문")
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "이어감"}))            # 읽던 세션은 계속 저장

    # --- 규칙 블록 1단계 (PLAN-block-size §7) ---
    def test_rules_items_kept_and_save_help_dedup(self):
        lines = (WL.parents[1] / "adapters/rules.md").read_text().split("\n")
        have = {hashlib.sha256(l.encode()).hexdigest()[:16] for l in lines}
        for n, h in self.RULES_2_24_2.items():
            self.assertEqual(h in have, n not in self.REPLACED, f"2.24.2 rules.md {n}행")  # 교체한 두 줄 외에는 글자 하나 바뀌지 않았다
        text = "\n".join(lines)
        for part in ("`auto=on`이면 첫 기록 대상 요청", "④ 기존 작업이 하나도 없으면", "`reassign <잘못된 id> <맞는 id>", "`| FORK`가 보이면",
                     '"기록하지 마"·"워크로그 꺼"는 `off --quote', "`기록: <id> 새 작업으로 시작(제목 자동)`",
                     "- COMPLETED·HANDOFF save의 waiting에는 기존 대기 항목을 글자 그대로 둔 채 '남은 한계: …' 항목을 따로 더한다",  # 2.29.0 U26
                     "원래 범위에서 할 확인을 같은 형식으로 `waiting`에 둔다. next_action에는 지금 할 수 있는 일만 적는다",  # 2.29.0 U27 v3
                     "- 결정·제약에는 출처가 붙는다. `[U]`는 사용자 발언(REQUEST·APPROVAL·D_USER), `[M]`은 모델 판단(D_AGENT 등)."):  # 2.30.0
            self.assertIn(part, text)
        wl = self.wl
        for gone in ("위임한 턴은 첫머리에", "지금 고른 방법·범위", "모델이 제안한 것은 사용자 발언과 같은 save에", "계속 지킬 금지·자료 범위만",
                     '"다음 요청까지 작성 보류"처럼', '"파일은 만들지 마"·"두 줄로 답해"', "운영 지시(도구·서브에이전트", "그런 인용은 결과의 self_quoted",
                     "제약 문장을 본문에 옮겨 적지 않는다", "기록이 바뀌었습니다", "소스 코드를 읽을 필요는 없다", "작업 선택 — 사용자가 지정한다"):
            self.assertNotIn(gone, wl.SAVE_HELP)                                                # 규칙과 겹치는 9줄·거부 처리·명령 목록
        tail = wl.SAVE_HELP.split("\n}\n", 1)[1].split("\n")
        self.assertEqual(len(tail), 7)                                                          # 2.38.0 U42: closed_topics 한 줄. 2.39.0 U44: 결과 두 줄
        self.assertTrue(tail[-1].startswith("명령: works(JSON 목록) · use <id> --quote · new-work"))  # 명령 목록 한 줄
        for back in ("id는 제목의 영문·숫자 슬러그, 한글만·숫자만이면 work·work-2", "show [--work <id>](현재 작업이 없으면 목록)",
                     "archive/reopen <id>(COMPLETED/ACTIVE로)", '"artifacts_moved": {',            # 2.26.0 (F09): 되살린 안내
                     "확인 안 된 가정·결과와 사용자 사정으로 못 한 확인도"):                            # 2.29.0 U27: waiting 설명 강화
            self.assertIn(back, wl.SAVE_HELP)
        r, out = run(self.root, "help")
        self.assertEqual(out, f"worklog core {wl.VERSION} (format worklog/2)\n{wl.SAVE_HELP}\n")
        spec = importlib.util.spec_from_file_location("inst_rules", INST)
        inst = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(inst)
        block = inst.rules("claude")
        self.assertIn(wl.SAVE_HELP.split("\n", 1)[1], block)                                    # 코어 help와 설치 블록의 {FORMAT}이 같다
        self.assertEqual(block.count("python3 -B wl.py"), 0)


class LongLedgerTest(unittest.TestCase):
    """TEST-SPEC-3 U1: 긴 원장(사건 40+)에서 결정 교체 사슬·산출물 요약·출처별 해제·COMPLETED 뒤 새 작업·주입 크기."""
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.d = self.root / ".worklog"

    def ok(self, result):
        r, out = result
        self.assertEqual(r, 0, out)
        return json.loads(out)

    def save(self, payload, session="s1"):
        return self.ok(run(self.root, "save", payload, session=session, tool="claude"))

    def test_long_ledger_consistency(self):
        self.ok(new_work(self.root, "long", tool="claude"))
        self.save({"type": "REQUEST", "summary": "시작", "quote": "주간 계획을 세워", "goal": "주간 계획",
                   "constraints": ["알림 등록 금지", "외부 게시 금지", "다른 프로젝트 자료 조회 금지"], "decisions": [{"text": "1화까지"}]})
        prev = "D1"
        for n in range(2, 8):  # 결정 교체 6회 연속
            self.save({"type": "D_USER", "summary": f"{n}화", "quote": f"{n}화까지", "decisions": [{"text": f"{n}화까지", "replaces": prev}]})
            prev = f"D{n}"
        self.save({"type": "RESULT", "summary": "모델 제약", "constraints": ["모델이 읽은 조건"]})
        for i in range(28):
            self.save({"type": "CHECKPOINT", "summary": f"진행 {i}"})
        arts = []
        for ep in (1, 2):  # 산출물 20개, 폴더 2개
            (self.root / f"out/EP0{ep}").mkdir(parents=True)
            for i in range(10):
                p = self.root / f"out/EP0{ep}/c{i}.md"
                p.write_text(f"7화까지 진행한다. 알림을 등록하지 않는다. 외부에 게시하지 않는다. 다른 프로젝트 자료를 조회하지 않는다. "
                             f"모델이 읽은 조건을 지킨다. 컷 {ep}-{i}")
                arts.append({"path": f"out/EP0{ep}/c{i}.md"})
        out = self.save({"type": "RESULT", "summary": "20개", "artifacts": arts,
                         "check": {"D7": "'7화까지 진행한다'", "C1": "'알림을 등록하지 않는다'", "C2": "'외부에 게시하지 않는다'",
                                   "C3": "'다른 프로젝트 자료를 조회하지 않는다'", "C4": "'모델이 읽은 조건을 지킨다'"}})
        self.assertEqual((out["self_quoted"], out["unreflected"]), ([], []))
        r, out = run(self.root, "save", {"type": "RESULT", "summary": "z", "constraints_remove": {"C1": "불편"}}, tool="claude")
        self.assertEqual(r, 2, out)  # [사용자] 제약은 사유만으로 해제되지 않는다
        self.save({"type": "RESULT", "summary": "모델 해제", "constraints_remove": {"C4": "조건 종료"}})
        self.save({"type": "D_USER", "summary": "사용자 해제", "quote": "알림은 이제 등록해도 돼", "constraints_remove": {"C1": "사용자 해제"}})
        self.save({"type": "D_USER", "summary": "끝", "quote": "이 작업은 끝났어", "status": "COMPLETED"})
        events = (self.d / "works/long/events.jsonl").read_text().splitlines()
        self.assertGreaterEqual(len(events), 40)
        s = json.loads((self.d / "works/long/state.json").read_text())
        self.assertEqual([x["id"] for x in s["decisions"]], ["D7"])
        self.assertEqual([x["id"] for x in s["constraints"]], ["C2", "C3"])
        self.assertEqual((s["status"], len(s["artifacts"]), len(s["superseded"]), len(s["removed_constraints"])), ("COMPLETED", 20, 6, 2))
        md = (self.d / "works/long/state.md").read_text()
        for text in ("현재 범위(최신 결정): D7: 7화까지", "## 산출물 — 20개, 폴더별 요약", "- out/EP01/ · 10개", "대체된 결정 6개·해제된 제약 2개"):
            self.assertIn(text, md)
        self.assertTrue(self.ok(run(self.root, "verify", extra=["--all"], tool="claude"))["ok"])
        r, out = run(self.root, "show", extra=["--work", "long"], tool="claude")
        self.assertEqual(r, 0, out)
        self.assertFalse(out.startswith("(현재 상태가 원장과"), "projection이 원장과 달라 다시 만들어졌다")
        ctx = json.loads(hook(self.root, "hook", session="s1")[1])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("## 현재 작업: long", ctx)
        self.assertLessEqual(len(ctx.encode()), 8192, f"현재 작업 주입 {len(ctx.encode())}B")
        self.ok(new_work(self.root, "next", session="s2", tool="claude"))
        ctx = json.loads(hook(self.root, "hook", session="fresh")[1])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("- 그 외 COMPLETED 1개: long · long (", ctx)
        self.assertLessEqual(len(ctx.encode()), 8192)



class Release2360Test(Base):
    """2.36.0 (U35): on an explicit request to complete the whole work the model saves the completion first and ends with the
    completion item's numbered questions only; the close-question item itself is as in 2.35.0."""

    def test_completion_item_orders_whole_work_completion(self):
        lines = (WL.parents[1] / "adapters/rules.md").read_text().split("\n")
        self.assertEqual(len(lines), 28)                                                             # 문장만 더했다(행 수 불변)
        done = [l for l in lines if l.startswith("- COMPLETED·HANDOFF save의 waiting에는 기존 대기 항목을 글자 그대로 둔 채")]
        self.assertEqual(len(done), 1)
        self.assertTrue(done[0].endswith('아래 project.md 권유도 하는 턴이면 "2. project.md에 넣을까요?"를 같은 목록에 더한다. '
                                         "사용자가 작업 전체의 완료를 명시적으로 요청한 턴에는 완료 save를 먼저 하고, 답변 끝 질문은 이 번호 목록만 쓴다"
                                         "(아래의 닫기 질문은 넣지 않는다. 닫기 후보 줄이 있어도 같다)."), done[0][-160:])
        close = [l for l in lines if l.startswith("- 하위 작업이 끝난 턴(배포·PR 병합·'끝났어'·'끝난 걸로')에는 다른 일을 하기 전에 먼저")]
        self.assertEqual(len(close), 1)
        self.assertTrue(close[0].endswith("를 한 번 묻고 승인 뒤 `close`를 실행한다(여러 작업 공통 규칙은 project.md 권유와 한 질문으로). "
                                          "옛 결정의 근거는 검색 모듈이 있으면 `find`, 없으면 `show --closed <label>`로 찾는다."), close[0][-120:])
        self.assertNotIn("작업 전체", close[0])                                                       # 닫기 질문 항목은 2.35.0 그대로(예외 문장은 여기 없다)
        self.assertEqual((lines.index(done[0]), lines.index(close[0])), (16, 18))                    # 17행·19행: '아래의 닫기 질문'이 실제로 아래에 있다


class Release2370Test(Base):
    """2.37.0 (U36): the state output of use·show folds to the show limit of --tool (codex 16,000B; WL_HOME/config.json
    "show_limit"), show --folded lists exactly what was folded, and the Codex SessionStart injection gets one line (D2)."""
    LINE = "use·show는 출력 상한(max_output_tokens)을 지정하지 않고 실행한다."

    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.d = self.root / ".worklog"
        self.ok(new_work(self.root, "t"))
        self.wl = load_wl()

    def home(self, **config):
        h = Path(tempfile.mkdtemp())
        (h / "config.json").write_text(json.dumps(dict({"update": "off"}, **config)))
        return {"WL_HOME": str(h)}

    def build(self, n=60, pad=60):
        """D1 Map:, D2..Dn open; D2–D6, D7–D8, D9–D10 closed in 3 groups; a constraint, a task, waiting; 14 open artifacts."""
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "d", "quote": "q", "decisions": [{"text": "Map: README를 먼저 본다"}]
                                        + [{"text": f"결정 {i} " + "가" * pad} for i in range(2, n + 1)]}))
        for ids, label in (("D2-D6", "v1"), ("D7-D8", "v2"), ("D9-D10", "v3")):
            self.ok(run(self.root, "close", {"ids": ids, "label": label, "note": f"{label} 묶음 " + "나" * 100}))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "c", "quote": "q", "constraints": ["게시 금지"], "waiting": ["답 대기"],
                                        "next_action": "검토", "tasks": [{"id": "T1", "text": "할 일 하나"}]}))
        for i in range(14):
            (self.root / f"a{i}.bin").write_bytes(b"\x00" + bytes([i]))                                # 비텍스트: check 선택
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "art", "artifacts": [{"path": f"a{i}.bin"} for i in range(14)]}))

    def fold(self, lim, tool="codex"):
        """show_state of the record in process: (text, plan); lim = bytes or None."""
        events = [json.loads(x) for x in (self.d / "works/t/events.jsonl").read_text().splitlines()]
        s = self.wl.fold(events)[0]
        return self.wl.show_state(s, self.wl.close_hint(events, s), "t", "t", tool, {"chars": None, "bytes": lim} if lim else None)

    def show(self, *extra, session="s1", tool="codex", env=None):
        r, out = run(self.root, "show", session=session, tool=tool, extra=["--tool", tool, "--work", "t", *extra], env=env)
        self.assertEqual(r, 0, out)
        return out

    @staticmethod
    def bare(root, cmd, *extra, env=None):
        """wl.py with no tool known unless env names one: clean_env() has no WL_TOOL and no tool session variable (this test
        process may run inside Claude Code or Codex)."""
        p = subprocess.run([sys.executable, "-B", str(WL), cmd, *extra, "--root", str(root)], capture_output=True, text=True,
                           env=dict(clean_env(), **(env or {})))
        return p.returncode, p.stdout

    def printed(self, cmd, session="s1", env=None):
        """Run a command exactly as the output printed it (fix F1), with no tool in the environment: only its own --tool counts."""
        r, out = self.bare(self.root, *shlex.split(cmd), env=env)
        self.assertEqual(r, 0, out)
        return out

    def folded_pages(self, env, text, session="s1"):
        """Every page of show --folded, reached only through the commands printed: the [Worklog 생략] line of text, then each
        page's 다음 쪽 line."""
        cmd = re.search(r"→ 접힌 부분: (show --folded --work t --tool codex)(?:\.|\n|$)", text).group(1)
        pages = [self.printed(cmd, session, env)]
        while pages[-1].rstrip("\n").splitlines()[-1].startswith("다음 쪽: "):
            n = len(pages) + 1
            self.assertEqual(pages[-1].rstrip("\n").splitlines()[-1], f"다음 쪽: show --folded {n} --work t --tool codex")
            pages.append(self.printed(pages[-1].rstrip("\n").splitlines()[-1][len("다음 쪽: "):], session, env))
        return pages

    @staticmethod
    def items(text):
        return [x for x in text.splitlines() if x.startswith("- ") and not x.startswith("- 접음: ")]

    def test_folds_in_order_only_as_far_as_needed(self):
        self.build()
        size = lambda t: len(t.encode())
        full, plan = self.fold(None)
        self.assertEqual(plan, {"artifacts": False, "cut": 0})                                       # 2.38.0 (U39): 닫힌 묶음 단계 없음
        self.assertIn("\n## 닫힌 묶음(끝난 하위 작업) — 3묶음. 목록은 show --closed, 내용은 show --closed <label>\n- 닫힌 결정도 효력이 있다. 정한 적이 있는지 답하거나 다시 정하기 전에, 묻지 말고 show --closed로 주제 목록을 보고 맞는 묶음을 연다\n", full)  # 기준 없이도 두 줄
        self.assertNotIn("- v1 (", full)
        self.assertIn(full, self.show(env=self.home(show_limit={"codex": {"bytes": size(full)}})))   # 기준 이하: 그대로
        self.assertNotIn("[Worklog 생략]", self.show(env=self.home(show_limit={"codex": {"bytes": size(full)}})))
        t1, p1 = self.fold(size(full) - 1)                                                           # ① 산출물 절만
        self.assertEqual(p1, {"artifacts": True, "cut": 0})
        self.assertIn("\n## 산출물 — 열린 14개\n- 접음: 목록 14줄 → show --folded --work t --tool codex\n", t1)
        self.assertNotIn("- a0.bin", t1)
        self.assertIn("\n## 닫힌 묶음(끝난 하위 작업) — 3묶음. 목록은 show --closed, 내용은 show --closed <label>\n- 닫힌 결정도 효력이 있다. 정한 적이 있는지 답하거나 다시 정하기 전에, 묻지 말고 show --closed로 주제 목록을 보고 맞는 묶음을 연다\n", t1)
        t3, p3 = self.fold(size(t1) - 1)                                                             # ② 가장 적게: 가장 오래된 열린 결정 하나
        self.assertEqual(p3, {"artifacts": True, "cut": 1})
        self.assertNotIn("- D11: ", t3)
        self.assertIn("- D12: ", t3)
        for t, lim in ((t1, size(full) - 1), (t3, size(t1) - 1)):
            self.assertLessEqual(size(t), lim)
        lines = t3.splitlines()
        title = next(i for i, x in enumerate(lines) if x.startswith("# Worklog 현재 상태 — t · t "))
        self.assertEqual(lines[title + 1], f"[Worklog 생략] 출력 기준(codex {size(t1) - 1:,}B)을 넘어 산출물 절(열린 산출물 14개)·"
                                           "오래된 열린 결정 D11 1건(최근 49건 남김) 접음 → 접힌 부분: show --folded --work t --tool codex")   # 제목 줄 바로 아래
        self.assertNotIn("닫힌 묶음 절", t3)
        t4, p4 = self.fold(500)                                                                     # 모든 단계: 최근 20건·보호 절은 남는다
        self.assertEqual(p4["cut"], 30)
        self.assertNotIn("- D40: ", t4)
        for kept in ("- D41: ", "- D60: ", "- C1: 게시 금지", "할 일 하나", "- 답 대기", "## 다음 행동\n검토"):
            self.assertIn(kept, t4)
        self.assertIn("- D1: Map: README를 먼저 본다", t4.split("## 유효 결정")[1])                     # Map 보호(목록에도 남음)
        self.assertIn("오래된 열린 결정 D11–D40 사이 30건(최근 20건 남김) 접음 → 접힌 부분: show --folded --work t --tool codex. "
                      f"접은 뒤에도 기준 초과({size(t4):,}B/500B): 긴 결정을 닫거나(close) config로 기준 조정\n", t4)
        for t in (t3, t4):                                                                          # ②·모든 단계 뒤에도 두 줄이 함께 남는다
            self.assertIn("\n## 닫힌 묶음(끝난 하위 작업) — 3묶음. 목록은 show --closed, 내용은 show --closed <label>\n- 닫힌 결정도 효력이 있다. 정한 적이 있는지 답하거나 다시 정하기 전에, 묻지 말고 show --closed로 주제 목록을 보고 맞는 묶음을 연다\n", t)

    def test_nothing_to_fold_is_not_within_the_limit(self):
        """Fix F2·F4: nothing folded and over the limit is said as such (not "안이다"), closing is advised only when there is
        an open decision, and a page past the one-line answer is refused like any page out of range."""
        tight = self.home(show_limit={"codex": {"bytes": 100}})
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "d", "quote": "q", "constraints": ["가" * 200]}))   # 결정 0건
        out = self.show(env=tight)
        self.assertRegex(out, r"\n\[Worklog 생략\] 출력 기준\(codex 100B\): 접을 절이 없어 기준 초과\([\d,]+B/100B\): "
                              r"열린 결정이 없고 접지 않는 절\(제약·대기·할 일 등\)만으로 넘는다\. config로 기준 조정\n")
        self.assertNotIn("긴 결정을 닫거나", out)
        state = self.fold(100)[0]
        self.assertEqual(self.show("--folded", env=tight),
                         "접힌 부분 없음: t의 show·use 출력은 접을 절이 없고, 접지 않는 절(제약·대기·할 일·최근 결정 등)만으로 "
                         f"출력 기준(codex 100B)을 넘는다({len(state.encode()):,}B/100B).\n")
        self.refused(run(self.root, "show", extra=["--tool", "codex", "--folded", "2"], env=tight),
                     "show --folded 2: 쪽 번호가 범위 밖입니다. 접힌 부분이 없어 1쪽(안내 한 줄)뿐입니다.")
        self.refused(run(self.root, "show", extra=["--tool", "claude", "--work", "t", "--folded", "2"], env=tight), "쪽 번호가 범위 밖입니다")
        self.refused(run(self.root, "show", extra=["--tool", "codex", "--folded", "²"], env=tight), "쪽은 1 이상의 정수입니다")
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "d2", "quote": "q", "decisions": [{"text": "하나"}]}))
        self.assertRegex(self.show(env=tight), r"기준 초과\([\d,]+B/100B\): 긴 결정을 닫거나\(close\) config로 기준 조정\n")
        wide = self.home(show_limit={"codex": {"bytes": 100000}})
        self.assertEqual(self.show("--folded", env=wide), "접힌 부분 없음: t의 show·use 출력이 출력 기준(codex 100,000B) 안이다.\n")

    def test_folded_page_over_limit_only_for_one_line(self):
        """Fix F3: headings and the next-page line count; a page is over the limit only when one line alone is, and says so."""
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "d", "quote": "q",
                                        "decisions": [{"text": "A" * 15850}] + [{"text": f"짧은 결정 {i}"} for i in range(2, 22)]}))
        out = self.show()                                                                            # 기본 16,000B
        self.assertIn("오래된 열린 결정 D1 1건(최근 20건 남김) 접음 → 접힌 부분: show --folded --work t --tool codex\n", out)
        pages = self.folded_pages(None, out)
        self.assertEqual(len(pages), 1)
        size = len(pages[0].encode())
        self.assertGreater(size, 16000)
        self.assertEqual(pages[0].splitlines()[0], f"# Worklog 접힌 부분 — t · t (출력 기준 codex 16,000B) — 이 쪽은 항목 하나로도 기준 초과({size:,}B/16,000B)")
        self.assertEqual(self.items(pages[0]), ["- D1: " + "A" * 15850 + " [U]"])

    def test_folded_interlocks_with_show_and_pages(self):
        self.build()
        size = lambda t: len(t.encode())
        full = self.fold(None)[0]
        t1 = self.fold(size(full) - 1)[0]
        t2 = self.fold(size(t1) - 1)[0]
        for lim in (size(full) - 1, size(t1) - 1, size(t2) - 1, 500):
            env = self.home(show_limit={"codex": {"bytes": lim}})
            expect = self.fold(lim)[0]
            sess = f"i{lim}"
            before = self.folded_pages(env, expect, session=sess)
            out = self.show(session=sess, env=env)
            self.assertIn(expect, out)                                                               # 출력 기준은 상태 부분에만
            pages = self.folded_pages(env, out, session=sess)                                        # 출력된 명령 그대로(F1)
            self.assertEqual(pages, before)                                                          # 못 본 사건을 읽어도 같다(결정적)
            shown, hidden = self.items(expect), [x for p in pages for x in self.items(p)]
            for line in set(self.items(full)):                                                       # 합치면 빠짐·중복 없음
                self.assertEqual(self.items(full).count(line), shown.count(line) + hidden.count(line), line)
            self.assertFalse(set(hidden) - set(self.items(full)))
            self.assertTrue(hidden)
            for p, page in enumerate(pages, 1):                                                      # 제목·안내 포함 쪽마다 기준 이하(F3)
                if size(page) > lim:                                                                 # 예외: 한 항목 쪽, 머리에 초과 크기
                    self.assertEqual(len(self.items(page)), 1, (lim, p))
                    self.assertIn(f" — 이 쪽은 항목 하나로도 기준 초과({size(page):,}B/{lim:,}B)", page.splitlines()[0])
                else:
                    self.assertNotIn("이 쪽은 항목 하나로도", page)
                if len(pages) > 1:
                    self.assertIn(f", {p}/{len(pages)}쪽)", page.splitlines()[0])
            if lim == 500:
                self.assertGreater(len(pages), 10)
                self.assertTrue(any(" (이어서)" in x for p in pages for x in p.splitlines()))
                self.refused(run(self.root, "show", session=sess, extra=["--tool", "codex", "--work", "t", "--folded", str(len(pages) + 1)], env=env),
                             f"쪽 번호가 범위 밖입니다. 접힌 부분은 {len(pages)}쪽입니다.")
            else:
                self.assertEqual(len(pages), 1)
        env = self.home(show_limit={"codex": {"bytes": size(t1) - 1}})
        page = self.show("--folded", env=env)
        self.assertTrue(page.startswith(f"# Worklog 접힌 부분 — t · t (출력 기준 codex {size(t1) - 1:,}B)\n\n## 산출물\n- a0.bin sha256:"), page)
        self.assertIn("\n\n## 접힌 오래된 열린 결정 — D11 1건, ", page)                                # 2.38.0 (U39): 닫힌 묶음 줄은 접힌 부분에 없다
        self.assertNotIn("닫힌 묶음", page)
        self.assertEqual(page, self.show("--folded", session="other", env=env))                     # 다른 세션(--work)도 같다
        self.refused(run(self.root, "show", extra=["--tool", "codex", "--folded", "0"], env=env), "쪽은 1 이상의 정수입니다")
        self.refused(run(self.root, "show", extra=["--tool", "codex", "--folded", "--closed"], env=env), "--closed·--json과 함께 쓰지 않습니다")
        self.assertEqual(self.show("--folded", tool="claude", env=env), "접힌 부분 없음: 도구 claude에는 출력 기준이 없어 t를 접지 않는다.\n")
        r, out = self.bare(self.root, "show", "--work", "t", "--folded", env=env)                    # 도구를 확인할 수 없는 실행: 기준 없음
        self.assertEqual((r, out), (0, "접힌 부분 없음: 이 실행은 도구를 확인할 수 없어(--tool·WL_TOOL·도구 세션 환경변수 없음) "
                                       "출력 기준이 없고 t를 접지 않는다.\n"))

    @staticmethod
    def over_text(text, lim):
        """'963자/950자 · 1,058B/500B' measured on the text as printed (not the core's own size)."""
        size = {"chars": len(text), "bytes": len(text.encode())}
        return " · ".join(f"{size[k]:,}{u}/{lim[k]:,}{u}" for k, u in (("chars", "자"), ("bytes", "B")) if lim.get(k) and size[k] > lim[k])

    def test_written_sizes_are_the_printed_sizes(self):
        """Fix R1-1: the size a one-line page or the show over note writes is the size of the text printed, also when the
        note itself pushes a second unit over its limit or a number to one more digit (astra's two inputs)."""
        for first, lim in ((808, {"chars": 950, "bytes": 500}), (845, {"chars": 980, "bytes": 500}),
                           (808, {"bytes": 500}), (808, {"chars": 900, "bytes": None})):
            root = Path(tempfile.mkdtemp())
            self.ok(new_work(root, "t"))
            self.ok(run(root, "save", {"type": "REQUEST", "summary": "d", "quote": "q",
                                       "decisions": [{"text": "A" * first}] + [{"text": f"keep{i}"} for i in range(20)]}))
            env = self.home(show_limit={"codex": lim})
            r, page = run(root, "show", extra=["--work", "t", "--tool", "codex", "--folded"], env=env)
            self.assertEqual(r, 0, page)
            head = page.splitlines()[0]
            self.assertTrue(head.endswith(f" — 이 쪽은 항목 하나로도 기준 초과({self.over_text(page, lim)})"), (lim, head, len(page), len(page.encode())))
            self.assertEqual(self.items(page), ["- D1: " + "A" * first + " [U]"])
        root = Path(tempfile.mkdtemp())                                                              # show의 초과 안내도 같다
        self.ok(new_work(root, "t"))
        self.ok(run(root, "save", {"type": "REQUEST", "summary": "d", "quote": "q", "decisions": [{"text": "하나 " + "가" * 30}]}))
        for lim in ({"chars": 120, "bytes": 100}, {"chars": 150, "bytes": 300}, {"bytes": 100}):
            env = self.home(show_limit={"codex": lim})
            out = run(root, "show", extra=["--work", "t", "--tool", "codex"], env=env)[1]
            state = out[out.index("# Worklog 현재 상태"):]                                            # 못 본 사건 없음(같은 세션이 저장)
            self.assertIn(f"접을 절이 없어 기준 초과({self.over_text(state, lim)}): 긴 결정을 닫거나(close) config로 기준 조정\n", state)

    def test_before_the_first_save(self):
        """Fix R1-2: before the first save show and show --folded measure the text show prints (title + 기록 없음)."""
        tight = self.home(show_limit={"codex": {"bytes": 50}})
        out = self.show(env=tight)
        self.assertEqual(out, f"# Worklog 현재 상태 — t · t\n[Worklog 생략] 출력 기준(codex 50B): 접을 절이 없어 기준 초과({len(out.encode()):,}B/50B): "
                              "첫 save 전이라 제목과 안내만으로 넘는다. config로 기준 조정\n기록 없음. 첫 save가 기록을 만든다.\n")
        self.assertEqual(self.show("--folded", env=tight), "접힌 부분 없음: t의 show·use 출력은 첫 save 전이라 접을 절이 없고, 제목과 안내만으로 "
                                                          f"출력 기준(codex 50B)을 넘는다({len(out.encode()):,}B/50B).\n")
        wide = self.home(show_limit={"codex": {"bytes": 100}})
        self.assertEqual(self.show(env=wide), "# Worklog 현재 상태 — t · t\n기록 없음. 첫 save가 기록을 만든다.\n")   # 기준 이내: 전과 같다
        self.assertEqual(self.show("--folded", env=wide), "접힌 부분 없음: t의 show·use 출력이 출력 기준(codex 100B) 안이다.\n")
        root = Path(tempfile.mkdtemp())                                                              # 기본 16,000B: 아주 긴 제목
        wid = self.ok(new_work(root, "Z" * 17000))["id"]
        out = run(root, "show", extra=["--work", wid, "--tool", "codex"])[1]
        self.assertGreater(len(out.encode()), 16000)
        self.assertIn(f"기준 초과({len(out.encode()):,}B/16,000B): 첫 save 전이라 제목과 안내만으로 넘는다. config로 기준 조정\n", out)
        folded = run(root, "show", extra=["--work", wid, "--tool", "codex", "--folded"])[1]
        self.assertEqual(folded, f"접힌 부분 없음: {wid}의 show·use 출력은 첫 save 전이라 접을 절이 없고, 제목과 안내만으로 "
                                 f"출력 기준(codex 16,000B)을 넘는다({len(out.encode()):,}B/16,000B).\n")

    def test_tool_found_without_flag(self):
        """2.37.0 (M23): without --tool the limit follows the call's tool as identity_how finds it — WL_TOOL, or the one tool
        session variable (a Codex shell has CODEX_THREAD_ID). No tool found, or claude: not folded (the 2.36.0 output)."""
        self.build()
        full = self.fold(None)[0]
        lim = len(self.fold(len(full.encode()) - 1)[0].encode()) - 1
        expect = self.fold(lim)[0]
        self.assertIn("[Worklog 생략]", expect)
        home = self.home(show_limit={"codex": {"bytes": lim}})
        folded = self.show("--folded", env=home)                                                     # --tool codex로 본 접힌 부분
        for i, found in enumerate(({"CODEX_THREAD_ID": "th-a"}, {"WL_TOOL": "codex", "WL_SESSION_ID": "ws-a"})):   # ① ②
            env = dict(home, **found)
            r, out = self.bare(self.root, "show", "--work", "t", env=env)
            self.assertIn(expect, out)
            r, out = self.bare(self.root, "show", env=dict(env, **{k: v + "x" for k, v in found.items() if k != "WL_TOOL"}))
            self.assertIn("현재 작업 없음", out)                                                       # 현재 작업 없는 세션: 목록(그대로)
            r, out = self.bare(self.root, "use", "t", "--quote", "이어서", env=env)
            self.assertTrue(out.startswith("[use] 현재 작업: t · "), out)
            self.assertIn(expect, out)
            r, out = self.bare(self.root, "show", env=env)                                           # use 뒤 현재 작업으로 show
            self.assertIn(expect, out)
            self.assertEqual(self.bare(self.root, "show", "--folded", env=env)[1], folded)
            cmd = re.search(r"→ 접힌 부분: (show --folded --work t --tool codex)(?:\.|\n|$)", out).group(1)   # ⑤ 안내 명령에 도구가 붙는다
            self.assertEqual(self.printed(cmd, env=home), folded)
        r, out = self.bare(self.root, "show", "--work", "t", env=home)                               # ③ 도구 없음: 2.36.0과 같은 전체
        self.assertIn(full, out)
        self.assertNotIn("[Worklog 생략]", out)
        claude = dict(home, CLAUDE_CODE_SESSION_ID="cl-a")                                           # ④ claude: 기본 기준 없음
        r, out = self.bare(self.root, "show", "--work", "t", env=claude)
        self.assertIn(full, out)
        self.assertNotIn("[Worklog 생략]", out)
        self.assertEqual(self.bare(self.root, "show", "--work", "t", "--folded", env=claude)[1], "접힌 부분 없음: 도구 claude에는 출력 기준이 없어 t를 접지 않는다.\n")
        on = dict(self.home(show_limit={"claude": {"bytes": lim}}), CLAUDE_CODE_SESSION_ID="cl-b")     # 설정으로 켜면 --tool 없이도
        self.assertIn("[Worklog 생략] 출력 기준(claude ", self.bare(self.root, "show", "--work", "t", env=on)[1])
        r, out = self.bare(self.root, "show", "--work", "t", env=dict(home, CODEX_THREAD_ID="x", CLAUDE_CODE_SESSION_ID="y"))
        self.assertEqual(r, 2)                                                                       # 변수 둘(U16): 거부 그대로
        self.assertIn("도구를 확정할 수 없습니다", json.loads(out)["error"])

    def test_use_folds_like_show(self):
        self.build()
        t2 = self.fold(len(self.fold(len(self.fold(None)[0].encode()) - 1)[0].encode()) - 1)
        lim = len(t2[0].encode()) - 1
        env = self.home(show_limit={"codex": {"bytes": lim}})
        r, out = run(self.root, "use", session="u1", extra=["t", "--quote", "이어서", "--tool", "codex"], env=env)
        self.assertEqual(r, 0, out)
        self.assertTrue(out.startswith("[use] 현재 작업: t · "), out)
        self.assertIn(self.fold(lim)[0], out)
        self.assertIn("[Worklog 생략] 출력 기준(codex", out)
        hidden = [x for p in self.folded_pages(env, out, session="u1") for x in self.items(p)]          # use가 출력한 명령 그대로
        self.assertIn("- D11: 결정 11 ", "\n".join(hidden))
        r, out = run(self.root, "use", session="u2", tool="claude", extra=["t", "--quote", "이어서", "--tool", "claude"], env=env)
        self.assertIn(self.fold(None)[0], out)                                                       # claude: 전부

    def test_default_limits_by_tool(self):
        self.build(n=80, pad=80)
        full = self.fold(None)[0]
        self.assertGreater(len(full.encode()), 16000)
        out = self.show()                                                                            # 기본: codex 16,000B
        self.assertIn(self.fold(16000)[0], out)
        self.assertIn("[Worklog 생략] 출력 기준(codex 16,000B)을 넘어 ", out)
        self.assertLessEqual(len(self.fold(16000)[0].encode()), 16000)
        for tool in ("claude", "agy", "pi"):                                                         # 다른 도구: 2.36.0과 같은 전체 출력
            out = self.show(session=f"x{tool}", tool=tool)
            self.assertIn(full, out)
            self.assertNotIn("[Worklog 생략]", out)
        r, out = self.bare(self.root, "show", "--work", "t")                                         # 도구를 확인할 수 없는 실행: 기준 없음
        self.assertIn(full, out)
        self.assertNotIn("[Worklog 생략]", out)
        self.assertEqual((self.d / "works/t/state.md").read_text(), self.wl.render(self.wl.fold(
            [json.loads(x) for x in (self.d / "works/t/events.jsonl").read_text().splitlines()])[0], "t", "t"))  # state.md는 전부

    def test_show_limit_config(self):
        self.build(n=80, pad=80)
        full = self.fold(None)[0]
        for conf in ("off", {"codex": "off"}, {"codex": {"bytes": None}}):                           # 끄기
            out = self.show(session="c", env=self.home(show_limit=conf))
            self.assertIn(full, out)
            self.assertNotIn("[Worklog 생략]", out)
        out = self.show(session="c", env=self.home(show_limit={"codex": {"bytes": 0}}))              # 0·잘못된 값은 무시(기본 16,000B)
        self.assertIn("출력 기준(codex 16,000B)", out)
        out = self.show(session="c", tool="claude", env=self.home(show_limit={"claude": {"bytes": 9000}}))   # 다른 도구에도 켠다
        self.assertIn("[Worklog 생략] 출력 기준(claude 9,000B)을 넘어 ", out)
        out = self.show(session="c", env=self.home(show_limit={"codex": {"chars": 8000}}))           # 글자 단위
        self.assertIn("[Worklog 생략] 출력 기준(codex 8,000자 · 16,000B)을 넘어 ", out)
        with mock.patch.object(self.wl, "home_json", return_value={"show_limit": "off"}):
            self.assertIsNone(self.wl.show_limit("codex"))
            self.assertEqual(self.wl.inject_limit("codex"), {"chars": 10000, "bytes": None})          # 주입 상한과 키가 따로다
        with mock.patch.object(self.wl, "home_json", return_value={"inject_limit": "off", "show_limit": {"pi": {"chars": 5}}}):
            self.assertIsNone(self.wl.inject_limit("codex"))
            self.assertEqual(self.wl.show_limit("pi"), {"chars": 5, "bytes": None})
            self.assertIsNone(self.wl.show_limit(None))
            self.assertIsNone(self.wl.show_limit("other"))

    def test_codex_sessionstart_line(self):
        self.build(n=12, pad=10)
        def ctx(tool, session, root=None, env=None):
            r, out = hook(root or self.root, "hook", session=session, tool=tool, env=env)
            self.assertEqual(r, 0, out)
            out = json.loads(out)
            return out["injectSteps"][0]["systemMessage"]["systemMessage"] if tool == "agy" else out["hookSpecificOutput"]["additionalContext"]
        use(self.root, session="p1")
        use(self.root, session="p2", tool="claude")
        provided = ctx("codex", "p1")
        self.assertIn("| PROVIDED |", provided)
        self.assertEqual(provided.split("\n")[2], self.LINE)                                         # 머리 끝(갱신·경고 줄이 없으면 셋째 줄)
        self.assertEqual(provided.replace(self.LINE + "\n", ""), ctx("claude", "p2"))                # 다른 도구는 이 줄만 없다
        tight = ctx("codex", "p1", env=self.home(inject_limit={"codex": {"chars": 300}}))
        self.assertIn("[Worklog 생략] 주입 상한", tight)
        self.assertEqual(tight.split("\n")[2], self.LINE)                                            # 안전망이 빼지 않는다
        none = ctx("codex", "n1")
        self.assertIn("| NO_CURRENT_WORK |", none)
        self.assertEqual(none.split("\n")[2], self.LINE)
        for tool in ("claude", "agy", "pi"):
            self.assertNotIn(self.LINE, ctx(tool, f"n{tool}"))
        empty = Path(tempfile.mkdtemp()).resolve()
        (empty / ".worklog").mkdir()
        text = ctx("codex", "e1", root=empty)
        self.assertIn("| EMPTY |", text)
        self.assertEqual(text.split("\n")[2], self.LINE)
        self.assertNotIn(self.LINE, ctx("claude", "e2", root=empty))
        outside = Path(tempfile.mkdtemp()).resolve()
        text = ctx("codex", "x1", root=outside)
        self.assertIn("| NOT_CONNECTED |", text)
        self.assertNotIn(self.LINE, text)
        self.ok(run(self.root, "off", extra=["--quote", "워크로그 꺼"]))
        text = ctx("codex", "p1")
        self.assertIn("| OFF |", text)
        self.assertNotIn(self.LINE, text)


if __name__ == "__main__":
    unittest.main()


class FinalPlanTest(unittest.TestCase):
    """2026-10-09 최종안: check 자기 인용 표시·비텍스트 산출물, Hook 자가 진단, 출처별 해제, goal·id 정리, COMPLETED 목록, 산출물 요약."""
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.d = self.root / ".worklog"

    def ok(self, result):
        r, out = result
        self.assertEqual(r, 0, out)
        return json.loads(out)

    def state(self, wid="t"):
        return json.loads((self.d / f"works/{wid}/state.json").read_text())

    def test_self_quoted_is_flagged_not_rejected(self):
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "constraints": ["알림 등록 금지"],
                                        "decisions": [{"text": "저녁 식사 후 11분"}]}))
        (self.root / "a.md").write_text("규칙: 알림 등록 금지.\n저녁 식사 후 11분 동안 적는다.")
        out = self.ok(run(self.root, "save", {"type": "RESULT", "summary": "s", "artifacts": [{"path": "a.md"}],
                                              "check": {"D1": "'11분 동안 적는다'", "C1": "'알림 등록 금지'"}}))
        self.assertEqual((out["self_quoted"], out["unreflected"]), (["C1"], []))  # 규칙 문장 그대로 = 증거 아님, 저장은 된다
        ev = json.loads((self.d / "works/t/events.jsonl").read_text().splitlines()[-1])
        self.assertEqual(ev["self_quoted"], ["C1"])
        out = self.ok(run(self.root, "save", {"type": "RESULT", "summary": "s2", "artifacts": [{"path": "a.md"}],
                                              "check": {"D1": "'11분 동안 적는다'", "C1": "미반영: 알림은 만들지 않았음"}}))
        self.assertEqual((out["self_quoted"], out["unreflected"]), ([], ["C1"]))

    def test_artifacts_moved(self):
        """D49 (2.26.0): save artifacts_moved {"old": "new"} replaces the recorded path in place (hash and event from this save),
        so artifacts_missing stops naming the old path. The new file must exist and the old path must be recorded."""
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "constraints": ["게시 금지"]}))
        (self.root / "note.md").write_text("메모 본문입니다.")
        (self.root / "b.md").write_text("다른 산출물")
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "s", "artifacts": [{"path": "note.md"}, {"path": "b.md"}],
                                        "check": {"C1": "미반영: 게시는 하지 않음"}}))
        (self.root / "docs").mkdir()
        os.replace(self.root / "note.md", self.root / "docs/note.md")
        self.assertEqual(self.ok(run(self.root, "skip", extra=["x"]))["artifacts_missing"], ["note.md(E0002)"])
        for moved, text in (({"note.md": "docs/none.md"}, "새 경로의 파일이 없습니다"), ({"x.md": "docs/note.md"}, "산출물 목록에 없는 경로"),
                            ({"note.md": "note.md"}, "같습니다"), (["note.md"], "artifacts_moved는")):
            r, out = run(self.root, "save", {"type": "CHECKPOINT", "summary": "옮김", "artifacts_moved": moved})
            self.assertEqual(r, 2, out)
            self.assertIn(text, json.loads(out)["error"])
        out = self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "옮김", "artifacts_moved": {"note.md": "docs/note.md"}}))
        self.assertNotIn("artifacts_missing", out)                                  # 체크 인용 없이 저장된다(이동은 새 산출물이 아님)
        digest = hashlib.sha256((self.root / "docs/note.md").read_bytes()).hexdigest()
        self.assertEqual(self.state()["artifacts"], [{"path": "docs/note.md", "sha256": digest, "event": "E0003"},
                                                     {"path": "b.md", "sha256": hashlib.sha256("다른 산출물".encode()).hexdigest(), "event": "E0002"}])
        ev = json.loads((self.d / "works/t/events.jsonl").read_text().splitlines()[-1])
        self.assertEqual(ev["changes"]["artifacts_moved"], {"note.md": {"path": "docs/note.md", "sha256": digest}})
        self.assertIn("docs/note.md", (self.d / "works/t/state.md").read_text())
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["ok"], True)
        self.assertNotIn("artifacts_missing", self.ok(run(self.root, "skip", extra=["x"])))

    def test_artifacts_moved_whole_mapping(self):
        """N01: the mapping is applied at once to the list before the move, whatever the key order; two moves to one path, a new
        path that is an unmoved artifact, and a cycle (swap) are refused before the append."""
        def setup():
            root = Path(tempfile.mkdtemp())
            self.ok(new_work(root, "t"))
            for name, text in (("a.md", "A"), ("b.md", "B"), ("x.md", "X")):
                (root / name).write_text(text)
            self.ok(run(root, "save", {"type": "RESULT", "summary": "s", "artifacts": [{"path": p} for p in ("a.md", "b.md", "x.md")]}))
            return root
        h = lambda text: hashlib.sha256(text.encode()).hexdigest()
        arts = lambda root: [(x["path"], x["sha256"]) for x in json.loads((root / ".worklog/works/t/state.json").read_text())["artifacts"]]
        for order in (("a.md", "b.md"), ("b.md", "a.md")):
            root = setup()                                                          # 연쇄: b→c, a→b
            os.replace(root / "b.md", root / "c.md")
            os.replace(root / "a.md", root / "b.md")
            chain = {"a.md": "b.md", "b.md": "c.md"}
            self.ok(run(root, "save", {"type": "CHECKPOINT", "summary": "chain", "artifacts_moved": {k: chain[k] for k in order}}))
            self.assertEqual(arts(root), [("b.md", h("A")), ("c.md", h("B")), ("x.md", h("X"))], order)
            self.assertTrue(self.ok(run(root, "verify", extra=["--all"]))["ok"])
            root = setup()                                                          # 교환(순환): 거부
            swap = {"a.md": "b.md", "b.md": "a.md"}
            r, out = run(root, "save", {"type": "CHECKPOINT", "summary": "swap", "artifacts_moved": {k: swap[k] for k in order}})
            self.assertEqual(r, 2, out)
            self.assertIn("순환", json.loads(out)["error"])
            self.assertEqual(len((root / ".worklog/works/t/events.jsonl").read_text().splitlines()), 1)
            (root / "d").mkdir()                                                    # 독립 이동 두 개
            os.replace(root / "a.md", root / "d/a.md")
            os.replace(root / "x.md", root / "d/x.md")
            two = {"a.md": "d/a.md", "x.md": "d/x.md"}
            keys = ("a.md", "x.md") if order[0] == "a.md" else ("x.md", "a.md")
            self.ok(run(root, "save", {"type": "CHECKPOINT", "summary": "two", "artifacts_moved": {k: two[k] for k in keys}}))
            self.assertEqual(arts(root), [("d/a.md", h("A")), ("b.md", h("B")), ("d/x.md", h("X"))], order)
        root = setup()
        for moved, text in (({"a.md": "x.md"}, "옮기지 않는 기존 산출물"), ({"a.md": "n.md", "b.md": "n.md"}, "겹칩니다")):
            (root / "n.md").write_text("N")
            r, out = run(root, "save", {"type": "CHECKPOINT", "summary": "bad", "artifacts_moved": moved})
            self.assertEqual(r, 2, out)
            self.assertIn(text, json.loads(out)["error"])

    def test_non_text_artifacts_need_no_quote(self):
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "constraints": ["폭력 과장 금지"]}))
        (self.root / "ep.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(range(256)))
        out = self.ok(run(self.root, "save", {"type": "RESULT", "summary": "그림", "artifacts": [{"path": "ep.png"}]}))  # check 생략 가능
        self.assertEqual(out["unreflected"], [])
        self.assertEqual(len(self.state()["artifacts"]), 1)
        r, out = run(self.root, "save", {"type": "RESULT", "summary": "그림 2", "artifacts": [{"path": "ep.png"}], "check": {"C1": "'폭력'"}})
        self.assertEqual(r, 2)
        self.assertIn("비텍스트", json.loads(out)["error"])
        out = self.ok(run(self.root, "save", {"type": "RESULT", "summary": "그림 3", "artifacts": [{"path": "ep.png"}],
                                              "check": {"C1": "미반영: 그림이라 인용 불가"}}))
        self.assertEqual(out["unreflected"], ["C1"])
        (self.root / "note.md").write_text("폭력 장면은 실루엣으로 처리했다.")
        r, out = run(self.root, "save", {"type": "RESULT", "summary": "둘", "artifacts": [{"path": "ep.png"}, {"path": "note.md"}]})
        self.assertEqual(r, 2)  # 텍스트 산출물이 하나라도 있으면 check 필수
        self.assertIn("산출물 대조 누락", json.loads(out)["error"])

    def test_decision_source_model_in_user_event(self):
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q",
                                        "decisions": [{"text": "11분"}, {"text": "3·5·3분 배분(모델 제안)", "source": "model"}]}))
        s = self.state()
        self.assertEqual([(d["id"], d["source"]) for d in s["decisions"]], [("D1", "user"), ("D2", "model")])
        md = (self.d / "works/t/state.md").read_text()
        self.assertIn("- D1: 11분 [U]", md)
        self.assertIn("- D2: 3·5·3분 배분(모델 제안) [M]", md)
        r, out = run(self.root, "save", {"type": "RESULT", "summary": "y", "decisions": [{"text": "z", "source": "user"}]})
        self.assertEqual(r, 2)  # 모델 사건에서 사용자 출처를 꾸밀 수 없다
        self.assertIn('"model"만', json.loads(out)["error"])

    def test_constraint_source_and_release_rule(self):
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "constraints": ["사용자 제약"]}))
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "y", "constraints": ["모델이 읽은 조건"],
                                        "decisions": [{"text": "3컷씩 나눔"}]}))
        s = self.state()
        self.assertEqual([(c["id"], c["source"]) for c in s["constraints"]], [("C1", "user"), ("C2", "model")])
        self.assertEqual(s["decisions"][0]["source"], "model")
        md = (self.d / "works/t/state.md").read_text()
        self.assertIn("- C1: 사용자 제약 [U]", md)
        self.assertIn("- C2: 모델이 읽은 조건 [M]", md)
        self.assertIn("- D1: 3컷씩 나눔 [M]", md)
        r, out = run(self.root, "save", {"type": "RESULT", "summary": "z", "constraints_remove": {"C1": "불편"}})
        self.assertEqual(r, 2)  # 사용자 제약은 사용자 출처 + quote
        self.assertIn("사용자 제약 ['C1']", json.loads(out)["error"])
        out = self.ok(run(self.root, "save", {"type": "RESULT", "summary": "z", "constraints_remove": {"C2": "조건이 바뀜"}}))  # 모델 제약: 사유만
        self.assertEqual(out["constraints"], ["C1: 사용자 제약 [U]"])
        out = self.ok(run(self.root, "save", {"type": "D_USER", "summary": "z", "quote": "풀어", "constraints_remove": {"C1": "사용자 해제"}}))
        self.assertEqual(out["constraints"], [])

    def test_work_id_and_goal_cleanup(self):
        out = self.ok(new_work(self.root, "던전디펜스 1화 제작"))
        self.assertEqual(out["id"], "work")  # 숫자만 남는 제목은 work
        out = self.ok(new_work(self.root, "새 작업: 웹툰 제작"))
        self.assertEqual((out["id"], out["title"]), ("work-2", "웹툰 제작"))  # 명령 접두어 제거
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "첫 저장"}))
        self.assertEqual(self.state("work-2")["goal"], "웹툰 제작")  # goal 생략 → 제목
        self.assertEqual(use(self.root, "work")[0], 0)
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "새 작업: 던전디펜스 1화 제작",
                                        "goal": "새 작업: 던전디펜스 1화 제작", "decisions": [{"text": "1화 60컷"}]}))
        self.assertEqual(self.state("work")["goal"], "던전디펜스 1화 제작")
        self.assertIn("현재 범위(최신 결정): D1: 1화 60컷", (self.d / "works/work/state.md").read_text())

    def test_completed_works_listed_and_usable(self):
        self.ok(new_work(self.root, "A", tool="claude"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "a", "quote": "q"}, tool="claude"))
        self.ok(new_work(self.root, "B", tool="claude"))
        self.ok(run(self.root, "archive", extra=["a"], tool="claude"))
        ctx = json.loads(hook(self.root, "hook", session="fresh")[1])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("- b · B · ACTIVE", ctx)
        self.assertNotIn("- a · A · COMPLETED", ctx)
        self.assertIn("- 그 외 COMPLETED 1개: a · A (", ctx)
        self.assertIn("[use] 현재 작업: a · A · COMPLETED", use(self.root, "a", session="fresh", tool="claude")[1])

    def test_hooks_seen_reported(self):
        (self.root / ".worklog").mkdir()  # 이미 연결된 폴더(연결한 세션은 2.21.0부터 경고를 내지 않는다: UserScopeTest)
        self.ok(new_work(self.root, "t", tool="claude"))
        out = self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}, tool="claude"))
        self.assertEqual(out["hooks"], {"session_start": False, "turn_start": False, "stop": False})
        self.assertIn("Hook 미작동 의심", out["warning"])
        self.assertEqual(out["warning"], "Hook 미작동 의심: 세션 파일에 Hook 기록이 없습니다(꺼짐·미신뢰·세션 ID 불일치 가능). "
                         "Codex는 /hooks에서 신뢰, Claude Code는 .claude/settings.local.json을 확인하고 사용자에게 보고하세요.")
        self.assertIn("[Worklog Hook 경고]", use(self.root, "t", tool="claude")[1])
        hook(self.root, "hook")  # SessionStart만 돌았다(`!` 셸 입력·다른 세션 알림으로 시작한 턴): Hook은 동작 중 → 경고 없음 (2.16.0)
        out = self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "y0"}, tool="claude"))
        self.assertEqual(out["hooks"], {"session_start": True, "turn_start": False, "stop": False})
        self.assertNotIn("warning", out)
        self.assertNotIn("[Worklog Hook 경고]", use(self.root, "t", tool="claude")[1])
        hook(self.root, "turn-start")
        out = self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "y"}, tool="claude"))
        self.assertEqual(out["hooks"], {"session_start": True, "turn_start": True, "stop": False})
        self.assertNotIn("warning", out)
        hook(self.root, "stop-hook")
        out = self.ok(run(self.root, "verify", extra=["--all"], tool="claude"))
        self.assertEqual(out["hooks"], {"session": "claude:s1", "session_start": True, "turn_start": True, "stop": True})
        self.assertEqual(out["warnings"], [])
        out = self.ok(run(self.root, "verify", extra=["--all"], tool="claude", session="other"))
        self.assertIn("warning", out["hooks"])  # 다른 세션 ID: Hook 기록 없음 → 경고
        out = self.ok(run(self.root, "skip", extra=["읽기"], tool="pi"))  # 2.24.0: pi hooks exist only with the user-level extension → reported, never warned
        self.assertEqual(out["hooks"], {"session_start": False, "turn_start": False, "stop": False})
        self.assertNotIn("warning", out)

    def test_stop_hook_advances_turn(self):
        """UserPromptSubmit 없이 시작하는 턴(`!` 셸 입력, 다른 세션의 알림)도 Stop Hook이 지나간 뒤에는 새 턴으로 센다 (2.16.0)."""
        turn = lambda: json.loads(session_file(self.root).read_text())["turn"]
        self.ok(new_work(self.root, "t", tool="claude"))  # selected_turn = 0
        self.assertEqual(hook(self.root, "stop-hook"), (0, ""))
        self.assertEqual(turn(), 1)  # 통과한 Stop이 턴을 넘긴다
        self.assertEqual(json.loads(hook(self.root, "stop-hook")[1])["decision"], "block")  # 턴 1: save·skip 없음 → 차단
        self.assertEqual(turn(), 1)  # 차단은 턴을 넘기지 않는다
        self.ok(run(self.root, "skip", extra=["알림만 받음"], tool="claude"))
        self.assertEqual(hook(self.root, "stop-hook"), (0, ""))
        self.assertEqual(turn(), 2)
        self.assertEqual(json.loads(hook(self.root, "stop-hook")[1])["decision"], "block")
        self.assertEqual(hook(self.root, "stop-hook", stop_hook_active=True), (0, ""))  # 한 번 막힌 뒤 다시 온 Stop: 통과하고 턴을 넘긴다
        self.assertEqual(turn(), 3)
        self.assertEqual(json.loads(hook(self.root, "stop-hook")[1])["decision"], "block")  # 턴 3도 자기 save·skip이 필요하다
        hook(self.root, "turn-start")  # 사용자 프롬프트: 번호가 하나 건너뛰어도 턴마다 다르기만 하면 된다
        self.assertEqual(turn(), 4)
        self.assertIn("Stop", json.loads(session_file(self.root).read_text())["hooks_seen"])

    def test_artifact_summary_in_state_md(self):
        self.ok(new_work(self.root, "t"))
        arts = []
        for ep in (1, 2):
            (self.root / f"out/EP0{ep}").mkdir(parents=True)
            for n in range(8):
                p = self.root / f"out/EP0{ep}/f{n}.txt"
                p.write_text(f"file {ep} {n}")
                arts.append({"path": f"out/EP0{ep}/f{n}.txt"})
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "16개", "artifacts": arts}))
        md = (self.d / "works/t/state.md").read_text()
        self.assertIn("## 산출물 — 16개, 폴더별 요약", md)
        self.assertIn("- out/EP01/ · 8개 · 최근 E0001", md)
        self.assertNotIn("sha256:", md)
        self.assertEqual(len(self.state()["artifacts"]), 16)  # 전체 목록은 state.json

    def test_new_work_notice_about_other_constraints(self):
        self.ok(new_work(self.root, "A"))
        self.assertNotIn("notice", self.ok(new_work(self.root, "B")))  # 제약 없는 작업은 안내 없음
        self.assertEqual(use(self.root, "a")[0], 0)
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "a", "quote": "q", "constraints": ["게시 완료라고 주장하지 않는다"]}))
        out = self.ok(new_work(self.root, "C"))
        self.assertIn("a 1개", out["notice"])
        self.assertIn("사용자에게 확인", out["notice"])


class CleanupTest(Base):
    """2.26.1: characterization tests added before the core cleanup (hook table, save helpers). Behaviour unchanged."""

    def test_codex_turn_start_and_stop_hook(self):
        """codex as its hooks run it: turn_id dedups UserPromptSubmit, a SessionStart repeat is silent, Stop blocks once per
        turn with {"decision": "block"} and records hook_keys (no agy marks)."""
        self.ok(new_work(self.root, "t", tool="codex"))
        sess = lambda: json.loads(session_file(self.root, "codex_s1").read_text())
        ctx = self.ctx(tool="codex", source="startup")
        self.assertIn("| PROVIDED |", ctx)
        self.assertEqual(hook(self.root, "hook", tool="codex", source="startup"), (0, ""))
        for kw, want in (({"turn_id": "t1"}, 1), ({"turn_id": "t1"}, 1), ({"turn_id": "t2"}, 2)):
            self.assertEqual(hook(self.root, "turn-start", tool="codex", **kw), (0, ""))
            self.assertEqual(sess()["turn"], want, kw)
        self.assertEqual((sess()["hook_keys"]["UserPromptSubmit"], sess()["agy_pre"], sess()["in_turn"]), ("t2", None, True))
        r, out = hook(self.root, "stop-hook", tool="codex")
        self.assertEqual((r, json.loads(out)["decision"]), (0, "block"))
        self.assertEqual((sess()["turn"], sess()["blocked_turn"], sess()["agy_stop"]), (2, 2, None))
        self.assertTrue(sess()["hook_keys"]["Stop"].startswith("2/0@"))
        self.assertEqual(hook(self.root, "stop-hook", tool="codex"), (0, ""))  # blocked once: pass, turn advances
        self.assertEqual((sess()["turn"], sess()["in_turn"]), (3, False))
        self.assertTrue(sess()["hook_keys"]["Stop"].startswith("3/0@"))
        hook(self.root, "turn-start", tool="codex", turn_id="t3")
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}, tool="codex"))
        self.assertEqual(hook(self.root, "stop-hook", tool="codex"), (0, ""))  # saved → pass
        self.assertEqual((sess()["turn"], sess()["blocked_turn"]), (5, 2))

    def test_drop_repeats(self):
        """drop_repeats (from cmd_save): source tags stripped, repeats of the state or of this save dropped (replaces kept),
        empty text refused with the constraint check first. In place, no disk."""
        wl = load_wl()
        state = {"constraints": [{"text": "알림 금지"}], "decisions": [{"text": "7분"}]}
        changes = {"constraints": ["[사용자] 알림 금지", "게시 금지", "게시  금지"],
                   "decisions": [{"text": "7분 [모델]"}, {"text": "7분", "replaces": "D1"}, {"text": "11분"}, {"text": "11 분"}]}
        ignored = wl.drop_repeats(changes, state)
        self.assertEqual(ignored, ["알림 금지", "게시  금지", {"text": "7분"}])
        self.assertEqual(changes, {"constraints": ["게시 금지"],
                                   "decisions": [{"text": "7분", "replaces": "D1"}, {"text": "11분"}, {"text": "11 분"}]})
        self.assertEqual(wl.drop_repeats({"waiting": []}, state), [])
        with self.assertRaisesRegex(wl.Reject, "^제약 내용이 비어 있습니다"):
            wl.drop_repeats({"constraints": ["[모델]"], "decisions": [{"text": "[사용자]"}]}, state)
        with self.assertRaisesRegex(wl.Reject, "^결정 내용이 비어 있습니다"):
            wl.drop_repeats({"decisions": [{"text": "x"}, {"text": " [사용자] "}]}, state)

    def test_check_quotes_function(self):
        """check_quotes (from cmd_save): (need, unreflected, self_quoted) or the same refusals as save."""
        wl = load_wl()
        state = {"decisions": [{"id": "D1", "text": "7분"}], "constraints": [{"id": "C1", "text": "알림 금지"}]}
        body = [wl.norm("수요일 저녁 7분 동안 적는다.\n알림 금지")]
        arts = [{"path": "a.md"}]
        cq = lambda check, a=arts, b=body: wl.check_quotes({"check": check}, a, b, state)
        self.assertEqual(wl.check_quotes({}, [], [], state), ([], [], []))
        with self.assertRaisesRegex(wl.Reject, r"^산출물 대조 누락: \['D1', 'C1'\]"):
            cq({})
        self.assertEqual(cq({"D1": "'저녁 7분 동안'", "C1": "미반영: 작업 방식"}), (["D1", "C1"], ["C1"], []))
        self.assertEqual(cq({"D1": "“저녁 7분 동안”", "C1": "'알림 금지'"}), (["D1", "C1"], [], ["C1"]))
        with self.assertRaisesRegex(wl.Reject, "^check D1의 미반영 이유가 비어"):
            cq({"D1": "미반영:  ", "C1": "'없는 문장입니다'"})
        with self.assertRaisesRegex(wl.Reject, "^check D1의 인용이 너무 짧습니다"):
            cq({"D1": "'7분'", "C1": "미반영: x"})
        with self.assertRaisesRegex(wl.Reject, "^check C1의 인용이 산출물에 없습니다"):
            cq({"D1": "'저녁 7분 동안'", "C1": "'없는 문장입니다'"})
        self.assertEqual(cq({"D1": "미반영: 그림", "X9": "'아무거나 넣음'"}, b=[]), (["D1"], ["D1"], []))  # 비텍스트만: 있는 id만
        with self.assertRaisesRegex(wl.Reject, "^check D1: 산출물이 모두 비텍스트"):
            cq({"D1": "'저녁 7분 동안'"}, b=[])


class Release2270Test(Base):
    """2.27.0: U16 tool guess guard, U12 once-per-session missing notes and artifacts_gone, U15 reassign --new."""
    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.d = self.root / ".worklog"

    def bare(self, *argv, env=None, payload=None):
        """A command without WL_TOOL/WL_SESSION_ID: the tool comes from --tool or the tool session variables in env."""
        p = subprocess.run([sys.executable, "-B", str(WL), *argv, "--root", str(self.root)], input=json.dumps(payload) if payload else "",
                           capture_output=True, text=True, env=dict(clean_env(), **(env or {})))
        return p.returncode, p.stdout

    def events(self, wid):
        return [json.loads(x) for x in (self.d / "works" / wid / "events.jsonl").read_text().splitlines()]

    def state(self, wid):
        return json.loads((self.d / "works" / wid / "state.json").read_text())

    # --- U16 ---
    def test_tool_guess_refused_with_two_session_variables(self):
        self.ok(new_work(self.root, "t", tool="claude"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}, tool="claude"))
        both = {"CLAUDE_CODE_SESSION_ID": "c1", "PI_SESSION_ID": "p1"}
        r, out = self.bare("use", "t", "--quote", "q", env=both)                       # 둘 다 있고 --tool 없음: 추정하지 않는다
        self.assertEqual(r, 2, out)
        err = json.loads(out)["error"]
        self.assertTrue(err.startswith("도구를 확정할 수 없습니다: CLAUDE_CODE_SESSION_ID(claude), PI_SESSION_ID(pi)가 함께 있습니다."), err)
        self.assertIn("--tool <codex|claude|agy|pi>", err)
        self.assertFalse((self.d / "sessions/claude_c1.json").exists())
        self.assertTrue(self.bare("use", "t", "--quote", "q", env={"PI_SESSION_ID": "p1"})[1].startswith("[use] 현재 작업: t"))  # 하나면 추정
        self.assertTrue((self.d / "sessions/pi_p1.json").exists())
        self.assertTrue(self.bare("use", "t", "--quote", "q", "--tool", "pi", env=dict(both, PI_SESSION_ID="p2"))[1].startswith("[use]"))
        self.assertTrue((self.d / "sessions/pi_p2.json").exists())                     # --tool pi: pi 변수의 세션
        self.assertFalse((self.d / "sessions/claude_c1.json").exists())
        save = {"work": "t", "type": "CHECKPOINT", "summary": "y"}
        r, out = self.bare("save", "--tool", "pi", env={"CLAUDE_CODE_SESSION_ID": "c1", "PI_SESSION_ID": "p3"}, payload=save)
        self.assertEqual(r, 2, out)
        self.assertTrue(json.loads(out)["error"].endswith("(이 호출: tool=pi session=p3, --tool 지정)"), out)
        r, out = self.bare("save", env={"PI_SESSION_ID": "p4"}, payload=save)
        self.assertIn("(이 호출: tool=pi session=p4, 환경변수 PI_SESSION_ID에서 추정)", json.loads(out)["error"])
        self.refused(run(self.root, "save", save, session="w1", tool="codex"), "show 먼저 실행하세요(작업 t).")
        self.refused(run(self.root, "save", save, session="w1", tool="codex"), "(이 호출: tool=codex session=w1, WL_TOOL)")
        self.ok(self.bare("save", "--tool", "pi", env={"PI_SESSION_ID": "p1"}, payload=save))
        self.refused(run(self.root, "save", {"type": "CHECKPOINT", "summary": "z"}, tool="claude"),
                     "기록이 바뀌었습니다(seq 1→2). show 후 다시 저장하세요. (이 호출: tool=claude session=s1, WL_TOOL)")
        # Hook 명령은 설치기가 늘 --tool을 넣는다: 변수가 둘이어도 그 도구의 세션으로 돈다
        r, out = hook(self.root, "hook", session="c9", tool="claude", env=both)
        self.assertIn("SessionStart | NO_CURRENT_WORK", json.loads(out)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(hook(self.root, "turn-start", session="c9", tool="claude", env=both), (0, ""))
        self.assertEqual(json.loads(hook(self.root, "stop-hook", session="c9", tool="claude", env=both)[1])["decision"], "block")
        s = json.loads(session_file(self.root, "claude_c9").read_text())
        self.assertEqual((s["turn"], s["blocked_turn"], sorted(s["hooks_seen"])), (1, 1, ["SessionStart", "Stop", "UserPromptSubmit"]))

    def test_tool_guess_refused_for_read_commands(self):
        """N-1: show·works·verify·off refuse two tool session variables the same way save·skip·use do (rc 2, nothing written);
        with no session variable at all they still run without a session, and --tool picks one."""
        both = {"CLAUDE_CODE_SESSION_ID": "c1", "PI_SESSION_ID": "p1"}
        r, out = self.bare("show", env=both)                                            # 미연결 폴더: 세션을 읽지 않아 예외(안내)
        self.assertEqual((r, "NOT_CONNECTED" in out, "도구를 확정할 수 없습니다" in out), (0, True, False), out)
        self.d.mkdir()                                                                  # 작업 없는 연결 폴더
        self.assertTrue(json.loads(self.bare("show", env=both)[1])["error"].startswith("도구를 확정할 수 없습니다"))  # 작업 없음 안내보다 먼저
        self.assertTrue(self.bare("show", env={"PI_SESSION_ID": "p1"})[1].startswith("Worklog 작업 없음."))           # 하나면 안내
        self.ok(new_work(self.root, "t", tool="claude"))
        for argv in (["show"], ["show", "--work", "t"], ["works"], ["verify"], ["verify", "--all"], ["off", "--quote", "꺼"]):
            r, out = self.bare(*argv, env=both)
            self.assertEqual(r, 2, (argv, out))
            self.assertTrue(json.loads(out)["error"].startswith("도구를 확정할 수 없습니다: CLAUDE_CODE_SESSION_ID(claude), "
                                                                "PI_SESSION_ID(pi)가 함께 있습니다."), (argv, out))
        self.assertFalse((self.d / "off").exists())                                    # off 거부: 표식을 쓰지 않는다
        self.assertFalse((self.d / "sessions/claude_c1.json").exists())
        self.assertFalse((self.d / "sessions/pi_p1.json").exists())
        self.assertTrue(self.bare("show")[1].startswith("현재 작업 없음."))              # 세션 변수 없음: 세션 없이 읽는다
        self.assertIsNone(json.loads(self.bare("works")[1])["current_work"])
        self.assertTrue(self.bare("show", "--tool", "claude", env=dict(both, CLAUDE_CODE_SESSION_ID="s1"))[1].startswith("# "))
        self.assertEqual(json.loads(self.bare("works", "--tool", "pi", env=both)[1])["current_work"], None)
        self.assertEqual(self.bare("verify", "--work", "t", env=both)[0], 0)            # --work: 세션을 읽지 않는다

    # --- U12 ---
    def test_missing_noted_once_per_session(self):
        """U12 A: each session sees a missing path(Eid) once; another session's own missing file is not hidden by it; a file that
        comes back and goes again stays quiet in that session; verify still lists it."""
        self.ok(new_work(self.root, "t", session="a"))
        (self.root / "a.md").write_text("A 본문")
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "a", "artifacts": [{"path": "a.md"}]}, session="a"))
        self.used(use(self.root, session="b"), "t")
        (self.root / "b.md").write_text("B 본문")
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "b", "artifacts": [{"path": "b.md"}]}, session="b"))
        run(self.root, "show", session="a")
        (self.root / "a.md").unlink()
        (self.root / "b.md").unlink()
        first = run(self.root, "show", session="a")[1]
        self.assertIn("a.md(E0001)", first)
        self.assertNotIn("b.md", first.split("\n")[0])                               # 알림 줄: 다른 세션이 기록한 것은 없다
        self.assertNotIn("산출물 없음", run(self.root, "show", session="a")[1])
        self.assertIn("b.md(E0002)", run(self.root, "show", session="b")[1])           # 다른 세션: 자기 것은 보인다
        self.assertNotIn("산출물 없음", run(self.root, "show", session="b")[1])
        self.assertEqual(json.loads(session_file(self.root, "codex_a").read_text())["missing_noted"], ["t:a.md(E0001)"])
        self.assertEqual(json.loads(session_file(self.root, "codex_b").read_text())["missing_noted"], ["t:b.md(E0002)"])
        (self.root / "a.md").write_text("A 본문")
        run(self.root, "show", session="a")
        (self.root / "a.md").unlink()
        self.assertNotIn("artifacts_missing", self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "c"}, session="a")))
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["works"][0]["artifacts"]["missing"], ["a.md(E0001)", "b.md(E0002)"])
        bad = json.loads(session_file(self.root, "codex_a").read_text())
        session_file(self.root, "codex_a").write_text(json.dumps(dict(bad, missing_noted="x")))  # 잘못된 값: 손상이 아니라 빈 목록
        self.assertIn("a.md(E0001)", run(self.root, "show", session="a")[1])

    def test_missing_noted_per_work(self):
        """N-2: the same path(Eid) in another work is reported again in the same session (the key carries the work id); an old
        key without the work id is read without error and only reports the missing file once more."""
        self.ok(new_work(self.root, "alpha", session="a"))
        (self.root / "b.md").write_text("알파")
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "a", "artifacts": [{"path": "b.md"}]}, session="a"))
        (self.root / "b.md").unlink()
        self.assertIn("b.md(E0001)", run(self.root, "show", session="a")[1])
        self.ok(new_work(self.root, "beta", session="a"))
        (self.root / "b.md").write_text("베타")
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "b", "artifacts": [{"path": "b.md"}]}, session="a"))
        (self.root / "b.md").unlink()
        self.assertIn("[Worklog 산출물 없음]", run(self.root, "show", session="a")[1])    # 다른 작업의 같은 b.md(E0001)
        self.assertNotIn("산출물 없음", run(self.root, "show", session="a")[1])
        path = session_file(self.root, "codex_a")
        self.assertEqual(json.loads(path.read_text())["missing_noted"], ["alpha:b.md(E0001)", "beta:b.md(E0001)"])
        path.write_text(json.dumps(dict(json.loads(path.read_text()), missing_noted=["b.md(E0001)"])))  # 작업 id 없는 옛 키
        self.assertIn("b.md(E0001)", run(self.root, "show", session="a")[1])
        self.assertEqual(json.loads(path.read_text())["missing_noted"], ["b.md(E0001)", "beta:b.md(E0001)"])

    def test_artifacts_gone(self):
        """U12 B′: save artifacts_gone [{path, reason}] drops recorded paths the user confirmed deleted from the list (no more
        artifacts_missing, not in verify missing, shown as verify gone) and keeps changes.artifacts_gone in the ledger."""
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "constraints": ["게시 금지"]}))
        for n in ("note.md", "b.md", "c.md"):
            (self.root / n).write_text("본문 " + n)
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "s", "artifacts": [{"path": n} for n in ("note.md", "b.md", "c.md")],
                                        "check": {"C1": "미반영: 게시는 하지 않음"}}))
        (self.root / "note.md").unlink()
        (self.root / "c2.md").write_text("옮긴 b")
        self.assertEqual(self.ok(run(self.root, "skip", extra=["x"]))["artifacts_missing"], ["note.md(E0002)"])
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["works"][0]["artifacts"],
                         {"missing": ["note.md(E0002)"], "changed": 0, "checked": 3})          # gone이 없으면 키도 없다
        for gone, extra, text in (([{"path": "x.md", "reason": "r"}], {}, "산출물 목록에 없는 경로입니다: x.md"),
                                  ([{"path": "note.md"}], {}, "reason이 비어 있습니다"),
                                  ([{"path": "note.md", "reason": "  "}], {}, "reason이 비어 있습니다"),
                                  ("note.md", {}, "artifacts_gone은"),
                                  ([{"path": "note.md", "reason": "r", "to": "y"}], {}, "artifacts_gone은"),
                                  ([{"path": "note.md", "reason": "r"}, {"path": "note.md", "reason": "r"}], {}, "두 번"),
                                  ([{"path": "b.md", "reason": "r"}], {"artifacts_moved": {"b.md": "c2.md"}}, "같은 save의")):
            r, out = run(self.root, "save", dict({"type": "CHECKPOINT", "summary": "지움", "artifacts_gone": gone}, **extra))
            self.assertEqual(r, 2, out)
            self.assertIn(text, json.loads(out)["error"])
        self.assertEqual(len((self.d / "works/t/events.jsonl").read_text().splitlines()), 2)
        out = self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "지움", "artifacts_gone": [
            {"path": "note.md", "reason": "사용자가 지웠다고 확인"}, {"path": "c.md", "reason": " 사용자가 필요 없다고 함 "}]}))
        self.assertNotIn("artifacts_missing", out)                                       # 파일이 남아 있는 c.md도 받는다
        ev = json.loads((self.d / "works/t/events.jsonl").read_text().splitlines()[-1])
        self.assertEqual(ev["changes"]["artifacts_gone"], [{"path": "note.md", "reason": "사용자가 지웠다고 확인"},
                                                           {"path": "c.md", "reason": "사용자가 필요 없다고 함"}])
        st = self.state("t")
        self.assertEqual([a["path"] for a in st["artifacts"]], ["b.md"])
        self.assertNotIn("artifacts_gone", st)                                           # state.json에 새 키 없음
        self.assertNotIn("note.md", (self.d / "works/t/state.md").read_text())
        v = self.ok(run(self.root, "verify", extra=["--all"]))
        self.assertTrue(v["ok"])
        self.assertEqual(v["works"][0]["artifacts"], {"missing": [], "changed": 0, "checked": 1, "gone": ["note.md(E0003)", "c.md(E0003)"]})
        self.refused(run(self.root, "save", {"type": "CHECKPOINT", "summary": "또", "artifacts_gone": [{"path": "note.md", "reason": "r"}]}),
                     "산출물 목록에 없는 경로입니다: note.md")
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "다시", "artifacts": [{"path": "c.md"}], "check": {"C1": "미반영: x"}}))
        self.assertEqual(self.ok(run(self.root, "verify"))["artifacts"]["gone"], ["note.md(E0003)"])  # 다시 기록한 경로는 gone에서 빠진다

    # --- U15 ---
    def call(self, fn, args, **patches):
        """An in-process command with module attributes patched (failure injection); (exit code, parsed JSON or None)."""
        buf, code = io.StringIO(), 0
        with mock.patch("sys.stdout", buf), contextlib.ExitStack() as stack:
            for name, value in patches.items():
                stack.enter_context(mock.patch.object(self.wl, name, value))
            try:
                fn(Namespace(**args))
            except SystemExit as e:
                code = e.code
        return code, (json.loads(buf.getvalue()) if buf.getvalue().strip() else None)

    def recipe(self):
        """recipe (E0001 decision+constraint, E0002 checkpoint) and memo (one constraint); session s1 (codex) on recipe, next turn."""
        self.ok(new_work(self.root, "memo"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "m", "quote": "메모", "constraints": ["메모는 한 줄"]}))
        self.ok(new_work(self.root, "recipe"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "가이드 형식", "quote": "표는 3열로",
                                        "decisions": [{"text": "표는 3열(읽기 쉬움)"}], "constraints": ["외부 게시 금지"]}))
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "진행"}))
        hook(self.root, "turn-start", session="s1", tool="codex")

    def test_reassign_new_creates_and_moves(self):
        self.recipe()
        argv = ["reassign", "recipe", "--new", "새 작업: Guide", "--events", "E0001", "--quote", "그건 새 작업 guide야"]
        out = self.ok(run(self.root, argv[0], extra=argv[1:]))
        self.assertEqual((out["from"], out["to"], out["created"], out["current_work"], out["refiled"], out["misfiled"]),
                         ("recipe", "guide", "guide", "guide", "E0001", "E0003"))
        self.assertEqual(out["decisions"], ["D1: 표는 3열(읽기 쉬움) [U]"])
        self.assertIn("다른 작업의 유효 제약은 이 작업에 적용되지 않습니다: memo 1개", out["notice"])
        w = self.index()["works"]["guide"]
        self.assertEqual((w["title"], w["status"], w["last_seq"]), ("Guide", "ACTIVE", 1))
        ev = self.events("guide")
        self.assertEqual((len(ev), ev[0]["type"], ev[0]["summary"], ev[0]["changes"]["goal"]), (1, "CORRECTION", "[refiled ← recipe] E0001", "Guide"))
        self.assertEqual(self.state("guide")["goal"], "Guide")
        self.assertEqual((self.state("recipe")["decisions"], self.state("recipe")["constraints"]), ([], []))
        self.assertEqual(self.events("recipe")[-1]["summary"], "[misfiled → guide] E0001")
        s = json.loads(session_file(self.root, "codex_s1").read_text())
        self.assertEqual((s["current_work"], s["new_work_id"], s["new_work_turn"], s["selected_turn"]), ("guide", "guide", 1, 1))
        self.assertTrue(self.ok(run(self.root, "verify", extra=["--all"]))["ok"])
        self.assertEqual(self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "이어감"}))["work"], "guide")  # 현재 작업 = guide
        self.refused(run(self.root, argv[0], extra=argv[1:]), "--new 제목의 작업 id guide가 이미 있습니다")   # 저장이 더 생긴 뒤: 이어 갈 대상 아님
        self.refused(run(self.root, "new-work", extra=["X", "--quote", "q"]), "이미 new-work로 작업 guide를")  # --new도 같은 턴 표식을 남긴다

    def test_reassign_new_refusals(self):
        self.recipe()
        self.refused(run(self.root, "reassign", extra=["recipe", "memo", "--new", "guide", "--events", "E0001", "--quote", "q"]),
                     "<맞는 id>(memo)와 --new를 함께 쓸 수 없습니다")
        self.refused(run(self.root, "reassign", extra=["recipe", "--new", " 새 작업: ", "--events", "E0001", "--quote", "q"]), "--new의 제목이 비어")
        self.refused(run(self.root, "reassign", extra=["recipe", "--new", "Memo", "--events", "E0001", "--quote", "q"]),
                     'reassign recipe memo --events E0001 --quote "<원문>"')                     # id 충돌: 그 작업으로 옮기라고 안내
        r = run(self.root, "reassign", extra=["recipe", "--new", "Recipe", "--events", "E0001", "--quote", "q"])  # N-3: 자기 자신
        self.refused(r, "--new 제목으로 만들 작업 id가 잘못된 작업의 id(recipe)와 같습니다. 다른 제목을 쓰세요.")
        self.assertNotIn("reassign recipe recipe", r[1])
        self.refused(run(self.root, "reassign", extra=["recipe", "--new", "guide", "--events", "E0009", "--quote", "q"]), "작업에 없는 사건")
        self.refused(run(self.root, "reassign", extra=["recipe", "--new", "guide", "--events", "E0001"]), "사용자 원문")
        self.assertEqual(sorted(self.index()["works"]), ["memo", "recipe"])                       # 거부는 아무것도 만들지 않는다
        self.ok(run(self.root, "new-work", extra=["Other", "--quote", "q"]))                       # 이번 턴에 이미 새 작업
        self.refused(run(self.root, "reassign", extra=["recipe", "--new", "guide", "--events", "E0001", "--quote", "q"]), "--force")
        self.assertNotIn("guide", self.index()["works"])
        out = self.ok(run(self.root, "reassign", extra=["recipe", "--new", "guide", "--events", "E0001", "--quote", "q", "--force"]))
        self.assertEqual(out["created"], "guide")
        self.ok(new_work(self.root, "던전디펜스"))                                                # 한글만: work
        hook(self.root, "turn-start", session="s1", tool="codex")
        out = self.ok(run(self.root, "reassign", extra=["recipe", "--new", "던전 2화", "--events", "E0002", "--quote", "q"]))
        self.assertEqual(out["created"], "work-2")                                               # new-work와 같은 규칙(충돌이 아님)

    def test_reassign_new_partial_then_retry(self):
        """A failure after the new work exists: partial names it (created); the same command again finds it by its title and does
        the missing steps without making "<id>-2"."""
        self.recipe()
        self.wl = load_wl()
        args = dict(arg="recipe", arg2=None, new="guide", events="E0001", quote="새 작업 guide야", root=str(self.root), tool="codex",
                    session="s1", force=False)
        real, n = self.wl.commit, [0]
        def commit(*a, **kw):
            n[0] += 1
            if n[0] == 1:
                raise OSError("commit 실패(시험)")
            return real(*a, **kw)
        code, res = self.call(self.wl.cmd_reassign, args, commit=commit)
        self.assertEqual((code, res["partial"], res["done"], res["created"]), (2, True, [], "guide"))
        self.assertEqual((self.index()["works"]["guide"]["last_seq"], (self.d / "works/guide").is_dir()), (0, True))
        out = self.ok(run(self.root, "reassign", extra=["recipe", "--new", "guide", "--events", "E0001", "--quote", "새 작업 guide야"]))
        self.assertEqual((out["to"], out["refiled"], out["misfiled"], out["current_work"]), ("guide", "E0001", "E0003", "guide"))
        self.assertNotIn("created", out)
        self.assertEqual(sorted(self.index()["works"]), ["guide", "memo", "recipe"])
        self.assertEqual(self.state("guide")["goal"], "guide")
        self.assertTrue(self.ok(run(self.root, "verify", extra=["--all"]))["ok"])
        self.refused(run(self.root, "reassign", extra=["recipe", "--new", "guide", "--events", "E0001", "--quote", "q"]), "이미 옮겼습니다")

    # --- 2.27.0 fix (검증 지적 N01~N03) ---
    def test_reassign_new_refuses_other_sessions_empty_work(self):
        """N01: another session's empty work with the --new title is not continued (no session marker for this refile): it is a
        slug clash; and the same-turn new-work refusal still applies to reassign --new."""
        self.ok(new_work(self.root, "recipe", session="a"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "seed", "quote": "q", "decisions": [{"text": "three columns"}]}, session="a"))
        self.ok(new_work(self.root, "guide", session="other", quote="other guide"))
        argv = ["recipe", "--new", "guide", "--events", "E0001", "--quote", "new guide"]
        self.refused(run(self.root, "reassign", session="a", extra=argv), "작업 id guide가 이미 있습니다")
        self.assertFalse((self.d / "works/guide/events.jsonl").exists())                 # other의 빈 작업은 그대로
        self.assertEqual(json.loads(session_file(self.root, "codex_a").read_text())["current_work"], "recipe")
        self.refused(run(self.root, "reassign", session="a", extra=["recipe", "--new", "guide2", "--events", "E0001", "--quote", "q"]),
                     "이번 턴에 이미 new-work로 작업 recipe")                              # 같은 턴의 두 번째 생성은 거부
        self.assertNotIn("guide2", self.index()["works"])

    def test_reassign_new_partial_on_create_failure(self):
        """N02: a failure while creating the --new work is a partial result (done, created when the work is in index.json), not a
        plain refusal; the same command by the same session then continues, by another session it is a slug clash (N01)."""
        self.recipe()
        self.wl = load_wl()
        real = self.wl.write_index
        def before_write(*a, **kw):
            raise OSError("index 쓰기 실패(시험)")
        args = dict(arg="recipe", arg2=None, new="guide", events="E0001", quote="새 작업 guide야", root=str(self.root), tool="codex",
                    session="s1", force=False)
        code, res = self.call(self.wl.cmd_reassign, args, write_index=before_write)         # index에 쓰기 전 실패
        self.assertEqual((code, res["partial"], res["done"]), (2, True, []), res)
        self.assertNotIn("created", res)
        self.assertNotIn("guide", self.index()["works"])
        self.assertEqual(json.loads(session_file(self.root, "codex_s1").read_text())["new_work_from"], "recipe:E0001")
        out = self.ok(run(self.root, "reassign", extra=["recipe", "--new", "guide", "--events", "E0001", "--quote", "새 작업 guide야"]))
        self.assertEqual((out["created"], out["to"], sorted(self.index()["works"])), ("guide", "guide", ["guide", "memo", "recipe"]))
        hook(self.root, "turn-start", session="s1", tool="codex")
        n = [0]
        def after_write(*a, **kw):
            real(*a, **kw)
            n[0] += 1
            if n[0] == 1:
                raise OSError("index 뒤 실패(시험)")
        args.update(new="notes", events="E0002")
        code, res = self.call(self.wl.cmd_reassign, args, write_index=after_write)          # index에 쓴 뒤 실패
        self.assertEqual((code, res["partial"], res["done"], res["created"]), (2, True, [], "notes"), res)
        self.assertEqual(self.index()["works"]["notes"]["last_seq"], 0)
        argv = ["recipe", "--new", "notes", "--events", "E0002", "--quote", "notes야"]
        self.refused(run(self.root, "reassign", session="s9", extra=argv), "작업 id notes가 이미 있습니다")  # 다른 세션은 이어 가지 않는다
        out = self.ok(run(self.root, "reassign", extra=argv))
        self.assertEqual((out["to"], out["refiled"]), ("notes", "E0001"))
        self.assertNotIn("created", out)
        self.assertEqual(sorted(self.index()["works"]), ["guide", "memo", "notes", "recipe"])
        self.assertTrue(self.ok(run(self.root, "verify", extra=["--all"]))["ok"])

    def test_artifacts_gone_path_aliases(self):
        """N03: artifacts_gone compares paths as one file (b.md, ./b.md, the absolute path): an alias in the same save's artifacts
        or twice in artifacts_gone is refused, and an alias names the recorded artifact (its spelling is what the change keeps)."""
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "constraints": ["게시 금지"]}))
        for n in ("b.md", "c.md"):
            (self.root / n).write_text("본문 " + n)
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "s", "artifacts": [{"path": "b.md"}, {"path": "c.md"}],
                                        "check": {"C1": "미반영: 게시는 하지 않음"}}))
        chk = {"check": {"C1": "미반영: x"}}
        for gone, extra, text in (([{"path": "b.md", "reason": "r"}], dict(chk, artifacts=[{"path": "./b.md"}]), "같은 save의"),
                                  ([{"path": "./b.md", "reason": "r"}], dict(chk, artifacts=[{"path": "b.md"}]), "같은 save의"),
                                  ([{"path": "b.md", "reason": "r"}], dict(chk, artifacts=[{"path": str(self.root / "b.md")}]), "같은 save의"),
                                  ([{"path": "b.md", "reason": "r"}, {"path": "./b.md", "reason": "r"}], {}, "두 번")):
            r, out = run(self.root, "save", dict({"type": "RESULT" if "artifacts" in extra else "CHECKPOINT", "summary": "지움",
                                                  "artifacts_gone": gone}, **extra))
            self.assertEqual(r, 2, out)
            self.assertIn(text, json.loads(out)["error"])
        self.assertEqual(len(self.events("t")), 2)
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "지움", "artifacts_gone": [
            {"path": "./b.md", "reason": "사용자가 지웠다고 확인"}, {"path": str(self.root / "c.md"), "reason": "필요 없다고 함"}]}))
        self.assertEqual(self.events("t")[-1]["changes"]["artifacts_gone"], [{"path": "b.md", "reason": "사용자가 지웠다고 확인"},
                                                                             {"path": "c.md", "reason": "필요 없다고 함"}])
        self.assertEqual(self.state("t")["artifacts"], [])
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["works"][0]["artifacts"]["gone"], ["b.md(E0003)", "c.md(E0003)"])
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "다시", "artifacts": [{"path": "./b.md"}], "check": {"C1": "미반영: x"}}))
        self.assertEqual(self.ok(run(self.root, "verify"))["artifacts"]["gone"], ["c.md(E0003)"])  # ./b.md로 다시 기록: 같은 파일

    def test_verify_gone_absolute_path_recorded_again(self):
        """fix2: verify's gone list compares with path_key too, so a gone file recorded again by its absolute path leaves it."""
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}))
        (self.root / "b.md").write_text("본문")
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "s", "artifacts": [{"path": "b.md"}]}))
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "지움", "artifacts_gone": [{"path": "b.md", "reason": "사용자 확인"}]}))
        self.assertEqual(self.ok(run(self.root, "verify"))["artifacts"]["gone"], ["b.md(E0003)"])
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "다시", "artifacts": [{"path": str(self.root / "b.md")}]}))
        self.assertNotIn("gone", self.ok(run(self.root, "verify"))["artifacts"])


def mem_event(seq, at, changes, refs=(), kind="D_USER"):
    """An in-memory ledger event (no prev chain): enough for fold/render."""
    return {"v": 1, "seq": seq, "id": f"E{seq:04d}", "type": kind, "at": at, "tool": "codex", "session_id": "s1", "summary": f"e{seq}",
            "quote": "q", "refs": list(refs), "changes": changes, "prev": None, "core": "2.28.0"}


class Release2280Test(Base):
    """2.28.0: U19 time-ordered fold, U20 save --ts, U21 show --json, U22 module update notes, U17 update note wording."""
    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.d = self.root / ".worklog"

    def events(self, wid="t"):
        return [json.loads(x) for x in (self.d / "works" / wid / "events.jsonl").read_text().splitlines()]

    def state(self, wid="t"):
        return json.loads((self.d / "works" / wid / "state.json").read_text())

    # --- U19 ---
    def test_fold_applies_events_in_time_order(self):
        """An imported event (refs occurred_at) that happened before the event appended ahead of it: the later-in-time one wins
        next_action and is the latest decision; the D numbers follow append order (E0001 → D1) so a replaces keeps pointing at
        the same decision; seq/updated_at = last appended."""
        wl = load_wl()
        late = mem_event(1, "2026-10-23T10:00:05Z", {"decisions": [{"text": "늦은 결정"}], "next_action": "늦음"})
        early = mem_event(2, "2026-10-23T10:00:06Z", {"decisions": [{"text": "이른 결정"}], "next_action": "이름", "status": "PAUSED"},
                          refs=[{"occurred_at": "2026-10-23T10:00:01Z"}])
        s, n = wl.fold([late, early])
        self.assertEqual([(x["id"], x["text"], x["event"]) for x in s["decisions"]], [("D2", "이른 결정", "E0002"), ("D1", "늦은 결정", "E0001")])
        self.assertEqual((s["next_action"], s["status"], s["seq"], s["updated_at"]), ("늦음", "PAUSED", 2, "2026-10-23T10:00:06Z"))
        self.assertEqual(n, {"next_d": 3, "next_c": 1})
        self.assertIn("현재 범위(최신 결정): D1: 늦은 결정", wl.render(s, "t", "t"))
        third = mem_event(3, "2026-10-23T10:00:09Z", {"decisions": [{"text": "바꿈", "replaces": "D2"}]})
        s, _ = wl.fold([late, early, third])
        self.assertEqual([x["id"] for x in s["decisions"]], ["D1", "D3"])
        self.assertEqual(s["superseded"], [{"id": "D2", "by_event": "E0003"}])
        same_second = [mem_event(1, "2026-10-23T10:00:00Z", {"next_action": "a"}), mem_event(2, "2026-10-23T10:00:00Z", {"next_action": "b"})]
        self.assertEqual(wl.fold(same_second)[0]["next_action"], "b")  # 같은 초: seq 순
        odd = [mem_event(1, "2026-10-23T10:00:00Z", {"next_action": "a"}), mem_event(2, "어제", {"next_action": "b"})]
        self.assertEqual(wl.fold(odd)[0]["next_action"], "b")  # UTC 형식이 아닌 at: 앞 사건 자리에 남는다

    def test_at_set_back_keeps_append_order(self):
        """Without occurred_at an event never moves before an event appended earlier (running max of at): a ledger whose at run
        backwards (clock set back, at edited by hand) folds in append order as 2.27.0 did, with or without a replaces, and
        show·verify·save accept it."""
        wl = load_wl()
        a = mem_event(1, "2026-10-23T10:00:05Z", {"decisions": [{"text": "a"}], "next_action": "a", "status": "PAUSED"})
        b = mem_event(2, "2026-10-23T10:00:01Z", {"decisions": [{"text": "b", "replaces": "D1"}], "next_action": "b"})
        c = mem_event(2, "2026-10-23T10:00:01Z", {"next_action": "c", "status": "ACTIVE"})
        s, _ = wl.fold([a, b])                                                           # 이전 코어: b가 D1을 대체
        self.assertEqual(([x["id"] for x in s["decisions"]], s["superseded"], s["next_action"]), (["D2"], [{"id": "D1", "by_event": "E0002"}], "b"))
        s, _ = wl.fold([a, c])
        self.assertEqual((s["next_action"], s["status"], s["updated_at"]), ("c", "ACTIVE", "2026-10-23T10:00:01Z"))
        self.assertEqual(wl.time_order([a, c, mem_event(3, "2026-10-23T10:00:03Z", {})]), [0, 1, 2])

        for replaces in (True, False):
            with self.subTest(replaces=replaces):
                shutil.rmtree(self.d, ignore_errors=True)
                self.ok(new_work(self.root, "t"))
                self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "decisions": [{"text": "a"}],
                                                "next_action": "a"}))
                second = {"decisions": [{"text": "b", "replaces": "D1"}]} if replaces else {"decisions": [{"text": "b"}]}
                self.ok(run(self.root, "save", {"type": "D_USER", "summary": "y", "quote": "q", "next_action": "b", **second}))
                before = self.state()
                path = self.d / "works/t/events.jsonl"
                events, prev, lines = self.events(), None, []
                events[0]["at"] = "2099-01-01T00:00:00Z"                                  # 손 수정: 첫 사건이 뒤 사건보다 늦은 at
                for ev in events:
                    ev["prev"] = prev
                    line = json.dumps(ev, ensure_ascii=False, separators=(",", ":")).encode()
                    lines.append(line)
                    prev = wl.sha(line)
                path.write_bytes(b"\n".join(lines) + b"\n")
                (self.d / "works/t/state.json").unlink()
                r, text = run(self.root, "show")
                self.assertEqual(r, 0, text)
                self.assertEqual(self.state(), before)                                    # 투영 복구 결과 = 이전 코어 상태
                self.assertEqual(self.ok(run(self.root, "verify"))["ok"], True)
                out = self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "z", "next_action": "z"}))
                self.assertEqual((out["next_action"], self.state()["next_action"]), ("z", "z"))   # 새 사건은 맨 뒤

    def test_only_exact_occurred_at_counts(self):
        """refs occurred_at counts only as a string of exactly YYYY-MM-DDTHH:MM:SSZ (ASCII digits); other values a ledger may hold
        from before 2.28.0 (refs were not read then) leave the event in append order."""
        wl = load_wl()
        for odd in ("어제", "2026-10-23", "2026-10-23T10:00:00+00:00", "2026-10-23T10:00:00.5Z", 20261023, None,
                    "\u0662\u0660\u0662\u0666-10-23T10:00:00Z", "2026-10-23T10:00:00Z\n"):
            evs = [mem_event(1, "2026-10-23T10:00:05Z", {"next_action": "a"}), mem_event(2, "2026-10-23T10:00:06Z", {"next_action": "b"},
                                                                                   refs=[{"occurred_at": odd}])]
            self.assertIsNone(wl.occurred_at(evs[1]), odd)
            self.assertEqual(wl.fold(evs)[0]["next_action"], "b", odd)
        evs[1]["refs"] = [{"occurred_at": "2026-10-23T10:00:01Z"}]
        self.assertEqual(wl.fold(evs)[0]["next_action"], "a")                        # 정확한 형식이면 그 시각으로 끼어든다

    def test_unseen_order_knows_the_events_seen(self):
        """The unseen list is the whole ledger in time order, filtered by append position: E0001 at 10 s (seen), E0002 at 5 s (clock
        set back), E0003 imported at 6 s fold as E3, E1, E2, so the reader who saw E1 gets E3 before E2 in show, show --json and SessionStart."""
        wl = load_wl()
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "첫째", "quote": "q"}))
        use(self.root, "t", session="s2")
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "둘째"}))
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "셋째"}, extra=["--ts", self.ts_ago(60)]))
        path, prev, lines = self.d / "works/t/events.jsonl", None, []
        events = self.events()
        for ev, at in zip(events, ("2026-01-01T00:00:10Z", "2026-01-01T00:00:05Z", "2026-01-01T00:00:11Z")):
            ev["at"], ev["prev"] = at, prev
            line = json.dumps(ev, ensure_ascii=False, separators=(",", ":")).encode()
            lines.append(line)
            prev = wl.sha(line)
        events[2]["refs"] = [{"occurred_at": "2026-01-01T00:00:06Z"}]
        lines[2] = json.dumps(events[2], ensure_ascii=False, separators=(",", ":")).encode()
        path.write_bytes(b"\n".join(lines) + b"\n")
        self.assertEqual(wl.time_order(wl.read_events(self.d / "works/t")[0]), [2, 0, 1])
        self.assertEqual(run(self.root, "show")[0], 0)                                     # 투영 복구(s1)
        sess = self.d / "sessions/codex_s2.json"
        saw_one = sess.read_bytes()
        self.assertEqual(json.loads(saw_one)["last_seen"]["t"], 1)
        r, text = run(self.root, "show", session="s2")
        sect = text.split("## 이 세션이 아직 못 본 사건 (seq 2~3)\n")[1].splitlines()
        self.assertTrue(sect[0].startswith("- E0003") and sect[1].startswith("- E0002"), sect)
        sess.write_bytes(saw_one)
        out = self.show_json(session="s2")
        self.assertEqual([x["id"] for x in out["unseen"]], ["E0003", "E0002"])
        sess.write_bytes(saw_one)
        r, out = hook(self.root, "hook", session="s2", tool="codex")
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"].split("## 이 세션이 아직 못 본 사건 (seq 2~3)\n")[1].splitlines()
        self.assertTrue(ctx[0].startswith("- E0003") and ctx[1].startswith("- E0002"), ctx)

    def test_fixture_ledgers_fold_unchanged(self):
        """Ledgers without occurred_at keep their projections byte for byte (fixture sample-v2, two works)."""
        wl = load_wl()
        for wd in sorted((SAMPLE_V2 / ".worklog/works").iterdir()):
            events, _ = wl.read_events(wd)
            s, _ = wl.fold(events)
            title = json.loads((SAMPLE_V2 / ".worklog/index.json").read_text())["works"][wd.name]["title"]
            self.assertEqual(s, json.loads((wd / "state.json").read_text()), wd.name)
            self.assertEqual(wl.render(s, wd.name, title), (wd / "state.md").read_text(), wd.name)

    # --- U20 ---
    def ts_ago(self, seconds):
        import datetime
        return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_save_ts_refusals(self):
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}))
        for bad in ("2026-10-23 10:00:00", "2026-10-23T10:00:00+00:00", "2026-10-23T10:00:00.5Z", "2026-13-01T00:00:00Z", "어제",
                    "\u0662\u0660\u0662\u0666-10-23T10:00:00Z"):                     # 아랍 숫자: strptime은 받지만 정렬이 맞지 않는다
            self.refused(run(self.root, "save", {"type": "CHECKPOINT", "summary": "y"}, extra=["--ts", bad]), "--ts 형식: YYYY-MM-DDTHH:MM:SSZ(UTC)")
        for ahead in (3600, 30):                                                 # 유예 없음: 지금보다 뒤면 거부
            self.refused(run(self.root, "save", {"type": "CHECKPOINT", "summary": "y"}, extra=["--ts", self.ts_ago(-ahead)]), "--ts가 미래 시각입니다")
        self.refused(run(self.root, "save", {"type": "CHECKPOINT", "summary": "y", "refs": [{"occurred_at": self.ts_ago(60)}]}),
                     "save --ts")
        self.assertEqual(len(self.events()), 1)

    def test_save_ts_records_refs_and_folds_in_time_order(self):
        self.ok(new_work(self.root, "t"))
        old = self.ts_ago(3600)
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "decisions": [{"text": "최신 결정"}],
                                        "next_action": "최신"}))
        out = self.ok(run(self.root, "save", {"type": "D_USER", "summary": "가져온 사건", "quote": "옛 원문", "next_action": "옛것",
                                              "decisions": [{"text": "옛 결정"}], "refs": [{"kind": "block", "id": "B1"}]},
                          extra=["--ts", old]))
        ev = self.events()[-1]
        self.assertEqual(ev["refs"], [{"kind": "block", "id": "B1"}, {"occurred_at": old}])
        self.assertNotEqual(ev["at"], old)                                       # at = 기록 시각
        s = self.state()
        self.assertEqual(s["next_action"], "최신")                               # 나중에 저장됐지만 더 이른 사건: 상태를 덮지 않는다
        self.assertEqual([(x["id"], x["text"]) for x in s["decisions"]], [("D2", "옛 결정"), ("D1", "최신 결정")])
        self.assertEqual((s["seq"], out["seq"], out["next_action"]), (2, 2, "최신"))
        self.assertEqual(self.ok(run(self.root, "verify"))["ok"], True)
        r, text = use(self.root, "t", session="s2")
        self.assertIn(f"E0002 · codex:s1 · D_USER (가져옴 {old}) · 가져온 사건", text)
        lines = text.split("## 이 세션이 아직 못 본 사건")[1].splitlines()
        self.assertTrue(lines[1].startswith("- E0002") and lines[2].startswith("- E0001"), lines)  # 못 본 사건도 시각순
        self.assertIn("현재 범위(최신 결정): D1: 최신 결정", text)

    def test_save_ts_refused_where_a_reference_breaks(self):
        """An imported event placed before the decision it replaces, or one that takes a later event's target, is refused before the append."""
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "decisions": [{"text": "a"}]}))
        before = (self.d / "works/t/events.jsonl").read_bytes()
        self.refused(run(self.root, "save", {"type": "D_USER", "summary": "y", "quote": "q", "decisions": [{"text": "b", "replaces": "D1"}]},
                         extra=["--ts", self.ts_ago(3600)]), "자리에 놓으면 기록이 맞지 않습니다: replaces=D1")
        self.assertEqual((self.d / "works/t/events.jsonl").read_bytes(), before)
        self.ok(run(self.root, "save", {"type": "D_USER", "summary": "z", "quote": "q", "decisions": [{"text": "c", "replaces": "D1"}]}))
        self.refused(run(self.root, "save", {"type": "D_USER", "summary": "w", "quote": "q", "decisions": [{"text": "d", "replaces": "D1"}]},
                         extra=["--ts", self.ts_ago(1)]), "자리에 놓으면")  # z 앞이면 z의 대상을 빼앗고, 뒤면 D1이 이미 대체됐다: 어느 쪽이든 거부

    def test_archive_reports_the_folded_status(self):
        """archive/reopen answer with the status the fold gives: unchanged JSON when it is the one asked for, ok:false with the
        real status when a later-dated event (an occurred_at after now, from a clock set back) overrides it."""
        wl = load_wl()
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}))
        self.assertEqual(self.ok(run(self.root, "archive", extra=["t"])), {"ok": True, "work": "t", "status": "COMPLETED", "saved": "E0002", "seq": 2})
        self.assertEqual(self.ok(run(self.root, "reopen", extra=["t"])), {"ok": True, "work": "t", "status": "ACTIVE", "saved": "E0003", "seq": 3})
        path = self.d / "works/t/events.jsonl"
        prev = wl.sha(path.read_bytes().splitlines()[-1])
        ev = wl.new_event(self.events(), prev, "CHECKPOINT", "codex", "s1", "미래 시각 사건", None,
                          [{"occurred_at": "2099-01-01T00:00:00Z"}], {"status": "PAUSED"})
        with open(path, "ab") as f:
            f.write(json.dumps(ev, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
        self.assertEqual(run(self.root, "show")[0], 0)
        self.assertEqual(self.state()["status"], "PAUSED")
        r, out = run(self.root, "archive", extra=["t"])
        self.assertEqual(r, 2, out)
        self.assertEqual(json.loads(out), {"ok": False, "work": "t", "status": "PAUSED", "requested": "COMPLETED", "saved": "E0005", "seq": 5,
                                           "error": "상태를 바꾸지 못했습니다: 실제 PAUSED"})
        self.assertEqual((self.state()["status"], len(self.events())), ("PAUSED", 5))  # 사건은 남고 응답만 사실대로
        self.assertEqual(json.loads((self.d / "index.json").read_text())["works"]["t"]["status"], "PAUSED")

    def test_save_ts_refused_where_a_constraint_removal_breaks(self):
        """Like replaces: an imported constraints_remove placed before the constraint exists, or one that takes a later removal's
        target, is refused with the same wording before the append."""
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "constraints": ["외부 자료 금지"]}))
        before = (self.d / "works/t/events.jsonl").read_bytes()
        self.refused(run(self.root, "save", {"type": "D_USER", "summary": "y", "quote": "해제", "constraints_remove": {"C1": "해제"}},
                         extra=["--ts", self.ts_ago(3600)]), "자리에 놓으면 기록이 맞지 않습니다: constraints_remove C1")
        self.assertEqual((self.d / "works/t/events.jsonl").read_bytes(), before)
        self.ok(run(self.root, "save", {"type": "D_USER", "summary": "z", "quote": "해제", "constraints_remove": {"C1": "해제"}}))
        self.refused(run(self.root, "save", {"type": "D_USER", "summary": "w", "quote": "해제", "constraints_remove": {"C1": "해제"}},
                         extra=["--ts", self.ts_ago(1)]), "자리에 놓으면")

    # --- U21 ---
    def show_json(self, *extra, session="s1"):
        r, out = run(self.root, "show", session=session, extra=["--json", *extra])
        self.assertEqual(r, 0, out)
        self.assertEqual(out.count("\n"), 1, out)                                # 한 덩이
        return json.loads(out)

    def test_show_json_work(self):
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "decisions": [{"text": "a"}]}))
        use(self.root, "t", session="s2")
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "s2가 한 일"}, session="s2"))
        (self.d / "project.md").write_text("- [P1] 공통 규칙\n")
        j = self.show_json()
        self.assertEqual({k: j[k] for k in ("format", "core", "work", "title")},
                         {"format": "worklog/2", "core": load_wl().VERSION, "work": "t", "title": "t"})
        self.assertEqual(j["state"], self.state())                               # state.json 그대로
        self.assertEqual(j["project"], "- [P1] 공통 규칙\n")
        self.assertEqual([(u["id"], u["type"], u["summary"]) for u in j["unseen"]], [("E0002", "RESULT", "s2가 한 일")])
        self.assertEqual(set(j["unseen"][0]), {"id", "type", "at", "summary"})
        self.assertEqual(self.show_json()["unseen"], [])                         # 텍스트 show처럼 본 것으로 기록된다
        self.assertEqual(json.loads(session_file(self.root, "codex_s1").read_text())["last_seen"]["t"], 2)
        self.assertNotIn("못 본 사건", run(self.root, "show")[1])

    def test_show_json_projection_repaired_and_imported_unseen(self):
        self.ok(new_work(self.root, "t"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q"}))
        old = self.ts_ago(600)
        use(self.root, "t", session="s2")
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "옛 사건"}, session="s2", extra=["--ts", old]))
        (self.d / "works/t/state.json").write_text("{}\n")
        j = self.show_json()
        self.assertEqual(j["state"], self.state())
        self.assertNotEqual(self.state(), {})                                   # 원장에서 다시 만들었다
        self.assertTrue(any("다시 만들었다" in n for n in j["notes"]), j["notes"])
        self.assertEqual(j["unseen"][0]["occurred_at"], old)
        self.assertIsNone(j["project"])

    def test_show_json_no_work_and_not_connected(self):
        j = self.show_json()                                                      # 연결되지 않은 폴더
        self.assertEqual(j, {"format": "worklog/2", "core": load_wl().VERSION, "work": None, "works": [], "connected": False})
        self.assertFalse(self.d.exists())                                         # show --json도 폴더를 만들지 않는다
        self.ok(new_work(self.root, "t"))
        self.ok(new_work(self.root, "u"))
        j = self.show_json(session="other")                                       # 이 세션에는 현재 작업이 없다
        self.assertEqual((j["work"], j["works"]), (None, self.ok(run(self.root, "works", session="other"))["works"]))  # works 명령과 같은 목록
        self.assertEqual(sorted(w["id"] for w in j["works"]), ["t", "u"])
        self.assertEqual(self.show_json("--work", "t", session="other")["work"], "t")

    # --- U22·U17 ---
    def note_with(self, files):
        """update_note() with a WL_HOME holding these JSON files (str value = raw text)."""
        wl, home = load_wl(), Path(tempfile.mkdtemp())
        for name, value in files.items():
            (home / name).write_text(value if isinstance(value, str) else json.dumps(value))
        with mock.patch.object(wl, "WL_HOME", home):
            return wl, wl.update_note()

    def test_module_update_lines(self):
        cfg = {"update": "notify"}
        cache = {"checked_at": "2026-10-23T00:00:00Z", "modules": {
            "worklog-mods": {"current": "0.1.0", "latest": "0.2.0", "error": None},
            "worklog-jev": {"current": "1.0.0", "latest": "1.0.0", "error": None},
            "worklog-scan": {"current": "0.1.0", "latest": "0.9.0", "error": None}}}           # scan은 modules.json에 없다
        reg = {"worklog-mods": {"version": "0.1.0", "source": "https://github.com/BUGGIEEEEE/worklog-mods", "installed_at": "x"},
               "worklog-jev": {"version": "1.0.0", "source": "https://github.com/BUGGIEEEEE/worklog-jev"}, "other": {"version": "9.0.0"}}
        _, note = self.note_with({"config.json": cfg, "update.json": cache, "modules.json": reg})
        self.assertEqual(note, "[Worklog 갱신 안내] 모듈 worklog-mods v0.2.0 사용 가능(현재 v0.1.0). 에이전트는 자동 갱신하지 않는다. "
                               "사용자가 그 모듈의 설치기로 갱신한다.\n")
        reg["worklog-mods"]["version"] = "0.2.0"                                                      # 검사 뒤에 갱신한 모듈: 안내 없음
        self.assertEqual(self.note_with({"config.json": cfg, "update.json": cache, "modules.json": reg})[1], "")
        for broken in (None, "{", "[]", json.dumps({"worklog-mods": "0.1.0"}), json.dumps({"worklog-mods": {"version": "v0.1"}})):
            files = {"config.json": cfg, "update.json": cache, **({"modules.json": broken} if broken is not None else {})}
            self.assertEqual(self.note_with(files)[1], "", broken)                                   # 없음·깨짐: 조용히 무시
        reg["worklog-mods"]["version"] = "0.1.0"
        cache["latest"] = "99.0.0"
        wl, note = self.note_with({"config.json": cfg, "update.json": cache, "modules.json": reg})
        core, mod = note.splitlines()                                                                 # 코어 안내 뒤에 모듈 줄
        self.assertTrue(core.startswith("[Worklog 갱신 안내] v99.0.0 사용 가능") and "모듈 worklog-mods" in mod, note)
        self.assertEqual(self.note_with({"config.json": {"update": "off"}, "update.json": cache, "modules.json": reg})[1], "")

    def test_core_update_line_wording(self):
        """U17: [Worklog …] head and one thing to do, for the new version, applied, major and failure lines."""
        wl, note = self.note_with({"config.json": {"update": "notify"}, "update.json": {"checked_at": "x", "latest": "99.0.0"}})
        cmd = f"python3 -B {shlex.quote(str(WL.resolve()))} update"
        self.assertEqual(note, f"[Worklog 갱신 안내] v99.0.0 사용 가능(현재 {wl.VERSION}). "            # 갱신 전 로컬 CHANGELOG에는 그 절이 없다
                               "바뀐 것: https://github.com/BUGGIEEEEE/worklog/blob/v99.0.0/CHANGELOG.md. "
                               f"에이전트는 자동 갱신하지 않는다. 사용자가 실행: {cmd}\n")
        note = self.note_with({"config.json": {"update": "notify"}, "update.json": {"checked_at": "x", "latest": "99.0.0", "error": "e"}})[1]
        self.assertEqual(note, f"[Worklog 갱신 실패] v99.0.0 갱신 실패: e. 에이전트는 다시 시도하지 않는다. 사용자가 원인을 확인한 뒤 실행: {cmd}\n")
        note = self.note_with({"config.json": {"update": "notify"}, "update.json": {"checked_at": "x", "latest_major": "100.0.0"}})[1]
        self.assertIn("새 주 버전 v100.0.0 사용 가능", note)
        self.assertIn("에이전트는 자동 갱신하지 않는다. 사용자가", note)
        note = self.note_with({"config.json": {"update": "notify"},
                               "update.json": {"applied": {"from": "0.0.1", "to": wl.VERSION, "at": wl.now()}}})[1]
        self.assertTrue(note.startswith(f"[Worklog 갱신] 코어를 v0.0.1에서 v{wl.VERSION}으로 갱신했다(") and note.endswith(f"{cmd} rollback\n"), note)

    def load_update(self, home):
        spec = importlib.util.spec_from_file_location("wl_update", WL.parents[1] / "tools/update.py")
        mod = importlib.util.module_from_spec(spec)
        with mock.patch.dict(os.environ, {"WL_HOME": str(home)}):
            spec.loader.exec_module(mod)
        return mod

    def test_update_py_module_tag_names(self):
        """Only whole tag names v1.2.3 or 1.2.3 count: vv999.0.0, v1.2, release-1.0.0, releases/v999.0.0, 1.0.0-rc1 and non-ASCII
        digits are skipped."""
        up = self.load_update(Path(tempfile.mkdtemp()))
        names = ["vv999.0.0", "v1.2", "release-1.0.0", "releases/v999.0.0", "v9.0.0-rc1", "v\u0661.0.0", "v0.3.0", "0.2.9", "v0.3.0^{}"]
        out = "".join(f"{i}\trefs/tags/{n}\n" for i, n in enumerate(names))
        with mock.patch.object(up, "git", lambda *a, timeout=None: (0, out, "")):
            self.assertEqual(up.module_tags("https://example.invalid/m"), ("0.3.0", None))
        with mock.patch.object(up, "git", lambda *a, timeout=None: (0, "a\trefs/tags/vv999.0.0\nb\trefs/tags/v1.2\n", "")):
            self.assertEqual(up.module_tags("https://example.invalid/m"), (None, None))

    def test_update_py_checks_module_tags(self):
        home = Path(tempfile.mkdtemp())
        up = self.load_update(home)
        self.assertEqual(up.check_modules(), {})                                                      # modules.json 없음
        (home / "modules.json").write_text("{")
        self.assertEqual(up.check_modules(), {})                                                      # 깨짐
        src = lambda n: f"https://github.com/BUGGIEEEEE/{n}"
        (home / "modules.json").write_text(json.dumps({
            "worklog-mods": {"version": "0.1.0", "source": src("worklog-mods")}, "worklog-jev": {"version": "1.0.0", "source": src("worklog-jev")},
            "worklog-scan": {"version": "0.1.0", "source": "file:///tmp/x"}, "worklog-global": "broken", "other": {"version": "1.0.0", "source": src("o")}}))
        asked = []
        def fake_git(*args, timeout=None):
            asked.append(args)
            if args[-1] == src("worklog-jev"):
                return 128, "", "fatal: unable to access\n"
            return 0, "a\trefs/tags/v0.1.0\nb\trefs/tags/v0.10.0\nc\trefs/tags/0.2.0\nd\trefs/tags/v1.0.0-rc1\ne\trefs/tags/nightly\n", ""
        with mock.patch.object(up, "git", fake_git):
            found = up.check_modules()
            with mock.patch.object(up, "is_clone", lambda: False):
                cache = up.check()
        self.assertEqual(found, {"worklog-mods": {"current": "0.1.0", "latest": "0.10.0", "error": None},
                                 "worklog-jev": {"current": "1.0.0", "latest": None, "error": "git ls-remote 실패: fatal: unable to access"},
                                 "worklog-scan": {"current": "0.1.0", "latest": None, "error": "source가 https:// 주소가 아니다"}})
        self.assertEqual([a[:3] for a in asked[:2]], [("ls-remote", "--tags", "--refs")] * 2)          # https 두 개만 물었다
        self.assertEqual(len(asked), 4)
        self.assertEqual(cache["modules"], found)                                                     # check()·background의 캐시에 들어간다
        self.assertEqual(json.loads((home / "update.json").read_text())["modules"], found)


def load_installer():
    spec = importlib.util.spec_from_file_location("inst_2290", INST)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Release2290Test(Base):
    """2.29.0: U25 skill reduced to arguments + a pointer to the block, U26·U27 rule sentences, U24 pi entries kept."""
    TOOLS = ("claude", "codex", "agy", "pi")
    SKILLS = {"claude": ".claude/skills/worklog/SKILL.md", "codex": ".agents/skills/worklog/SKILL.md",
              "agy": ".gemini/config/skills/worklog/SKILL.md", "pi": ".pi/agent/skills/worklog/SKILL.md"}

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        for d in (".claude", ".gemini/config", ".pi/agent"):
            (self.home / d).mkdir(parents=True)
        self.wl_home = self.root / "wl_home"
        self.wl_home.mkdir()
        (self.wl_home / "config.json").write_text('{"update": "off"}')
        self.env = dict(clean_env(), HOME=str(self.home), WL_HOME=str(self.wl_home))

    def install(self, *argv):
        p = subprocess.run([sys.executable, "-B", str(INST), *argv], capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return json.loads(p.stdout)

    # --- U25 ---
    def test_skill_is_arguments_and_block_pointer_only(self):
        inst = load_installer()
        for tool in self.TOOLS:
            text = inst.skill(tool)
            self.assertTrue(text.startswith("---\nname: worklog\ndescription: "), tool)
            self.assertIn("\n## 인자: on / off [이유]\n", text)
            self.assertIn(f"명령: `python3 -B {shlex.quote(str(WL))} <명령> --tool {tool}` — 프로젝트 루트에서 실행한다.\n", text)
            self.assertIn(inst.rules(tool).split("\n")[1], text)                     # 명령 줄 = 설치 블록 2행
            self.assertTrue(text.endswith("\n규칙은 CLAUDE.md/AGENTS.md(agy는 rules/worklog.md)의 Worklog 블록을 따른다.\n"))
            for gone in ("무엇으로 기록할지는 세 질문", "save 입력 형식", "| NOT_CONNECTED |", "위임(별도 세션)"):
                self.assertNotIn(gone, text)                                           # 규칙 사본은 넣지 않는다
            self.assertLess(len(text.encode()), 1500)
        old = {}
        for tool in self.TOOLS:
            self.install("--tool", tool, "--user")
            sk = self.home / self.SKILLS[tool]
            self.assertEqual(sk.read_text(), inst.skill(tool))
            old[tool] = inst.skill(tool).replace("규칙은 CLAUDE.md", inst.rules(tool) + "\n규칙은 CLAUDE.md")  # 2.28.x처럼 규칙 사본이 든 스킬
            sk.write_text(old[tool])
        hooks = {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file() and p.name in ("settings.json", "hooks.json", "worklog.ts")}
        guides = {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file() and p.name in ("CLAUDE.md", "AGENTS.md", "worklog.md")}
        self.assertEqual(len(hooks), 4)
        self.assertEqual(len(guides), 4)
        for tool in self.TOOLS:
            out = self.install("--tool", tool, "--user", "--dry-run")
            self.assertEqual(sorted(Path(c).name for c in out["changed"]), ["SKILL.md"], tool)  # 블록·Hook은 그대로(dry-run은 매니페스트를 세지 않는다)
            self.install("--tool", tool, "--user")
            self.assertEqual((self.home / self.SKILLS[tool]).read_text(), inst.skill(tool))
        self.assertEqual({p: p.read_bytes() for p in hooks}, hooks)                    # Hook 파일 바이트 불변
        self.assertEqual({p: p.read_bytes() for p in guides}, guides)                  # 블록 불변

    # --- U26·U27 ---
    def test_rules_u26_u27_sentences_in_block_and_save_help(self):
        lines = (WL.parents[1] / "adapters/rules.md").read_text().split("\n")
        status = next(i for i, l in enumerate(lines) if l.startswith("- `status`는 사용자가 작업이 끝났다고 말하기 전까지"))
        u26 = lines[status + 1]
        self.assertTrue(u26.startswith("- COMPLETED·HANDOFF save의 waiting에는 기존 대기 항목을 글자 그대로 둔 채 '남은 한계: …' 항목을 따로 더한다"
                              "(기존 항목을 '남은 한계'로 바꿔 적거나 합치지 않는다). 그 항목은 해소되거나 사용자가 그대로 두기로 할 때까지 "
                              "지우지 않고, 그대로 두기로 하면 그 항목만 빼고 decisions에 수용으로 남긴다(waiting은 전체 교체이므로 나머지 "
                              "대기 항목은 다시 적는다). 남은 한계를 둔 채 완료하면 답변 끝에 \"1. 이어 갈 작업이 있나요?\"처럼 번호를 붙인 "
                              "질문문으로 한 번 묻는다. 아래 project.md 권유도 하는 턴이면 \"2. project.md에 넣을까요?\"를 같은 목록에 더한다."), u26)  # 2.36.0: 끝에 한 문장이 더해졌다(Release2360Test가 고정). 2.29.0 문장은 그대로
        self.assertTrue(lines[status + 2].startswith("- 작업을 COMPLETED로 바꾸는 턴이나"))          # project.md 권유 줄은 바로 다음
        u27 = ("확인되지 않은 가정·결과는 `waiting`에 `확인 필요: <무엇>(무엇으로 확인되는지)`로 둔다. "
               "사용자가 자료·권한을 지금 줄 수 없다고 해서 범위를 좁혀 일했으면(예: 실제 자료 대신 예시, 운영 환경 대신 로컬) 그 사실은 제약이 아니고, "
               "원래 범위에서 할 확인을 같은 형식으로 `waiting`에 둔다. next_action에는 지금 할 수 있는 일만 적는다.")  # U27 v3(A+B)
        self.assertIn("② 다음 요청이 오면 저절로 끝나거나, 사용자가 자료·답·권한을 줘야 할 수 있는 일인가 → `waiting`.", "\n".join(lines))
        self.assertIn(u27, "\n".join(lines))
        self.assertNotIn("확인되지 않은 가정은 `waiting`에 `확인 필요: …`로 둔다", "\n".join(lines))
        wl = load_wl()
        self.assertIn("확인 안 된 가정·결과와 사용자 사정으로 못 한 확인도 constraints·next_action이 아니라 여기에 "
                      "'확인 필요: <무엇>(무엇으로 확인되는지)'로. COMPLETED·HANDOFF 뒤 수용한 항목만 빼고 나머지는 다시 적는다\n",
                      wl.SAVE_HELP)                                                    # U26 v2: waiting 주석 끝 구절
        self.assertIn('"확인 필요: 2화는 원작 282행부터라고 가정(원작 목차로 확인)", "확인 필요: 운영 DB에서 같은 결과(사용자가 접근 권한을 주면 실행)"', wl.SAVE_HELP)  # U27 v3(C)
        block = load_installer().rules("claude")
        for part in (u26[2:], u27):
            self.assertIn(part, block)                                                 # 설치 블록에 그대로 들어간다

    # --- U24 ---
    def test_pi_extension_keeps_earlier_entries(self):
        """Runs adapters/pi/worklog.ts under node with a stub core: a blocking Stop appends Worklog's item to the entries
        earlier extensions returned (pi 1.3.0 emitBoundary replaces the list with each return value); no block → nothing."""
        node = shutil.which("node")
        if not node:
            self.skipTest("node 없음")
        d = self.root / "pi"
        d.mkdir()
        (d / "package.json").write_text('{"type": "module"}')
        stub = d / "core_stub.py"
        stub.write_text("import pathlib, sys\nsys.stdin.read()\nprint(pathlib.Path(__file__).with_name('reply.json').read_text())\n")
        (d / "worklog.ts").write_text((WL.parents[1] / "adapters/pi/worklog.ts").read_text().replace("__WL__", json.dumps(str(stub))))
        (d / "harness.mjs").write_text(
            "const ext = (await import(new URL('./worklog.ts', import.meta.url))).default;\n"
            "const h = {};\n"
            "ext({ on: (name, fn) => { h[name] = fn; }, sendMessage() {} });\n"
            "const ctx = { cwd: '/x', sessionManager: { getSessionId: () => 's1' } };\n"
            "const out = [];\n"
            "for (const ev of JSON.parse(process.argv[2])) { const r = await h.agent_before_settle(ev, ctx); out.push(r === undefined ? null : r); }\n"
            "console.log(JSON.stringify(out));\n")
        review = {"type": "custom_message", "customType": "critic", "content": "검토하라", "display": True}
        events = json.dumps([{"entries": [review], "continue": True}, {"entries": []}, {}])

        def settle(reply):
            (d / "reply.json").write_text(json.dumps(reply))
            p = subprocess.run([node, str(d / "harness.mjs"), events], capture_output=True, text=True, cwd=str(d))
            if p.returncode and ("ERR_UNKNOWN_FILE_EXTENSION" in p.stderr or "strip-types" in p.stderr):
                self.skipTest("이 node는 .ts를 직접 읽지 못한다")
            self.assertEqual(p.returncode, 0, p.stderr)
            return json.loads(p.stdout)

        ours = {"type": "custom_message", "customType": "worklog", "content": "save하라", "display": True}
        self.assertEqual(settle({"decision": "block", "reason": "save하라"}),
                         [{"entries": [review, ours], "continue": True},                  # 앞 확장의 항목 뒤에 이어 붙인다
                          {"entries": [ours], "continue": True}, {"entries": [ours], "continue": True}])
        self.assertEqual(settle({}), [None, None, None])                                # 차단 없음: 아무것도 돌려주지 않아 앞 목록 유지


class Release2300Test(Base):
    """2.30.0 (U28): close·reopen --closed·show --closed, check exemption, SessionStart safety net, [U]/[M], path aliases,
    '다음:' only without a current work, find stub."""
    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.d = self.root / ".worklog"
        self.ok(new_work(self.root, "t"))

    def state(self, wid="t"):
        return json.loads((self.d / "works" / wid / "state.json").read_text())

    def events(self, wid="t"):
        return [json.loads(x) for x in (self.d / "works" / wid / "events.jsonl").read_text().splitlines()]

    def decide(self, *texts, **extra):
        self.n = getattr(self, "n", 0) + 1
        return self.ok(run(self.root, "save", dict({"type": "REQUEST", "summary": f"d{self.n}", "quote": "q",
                                                    "decisions": [{"text": t} for t in texts]}, **extra)))

    def close(self, **p):
        return run(self.root, "close", p)

    def home(self, **config):
        h = Path(tempfile.mkdtemp())
        (h / "config.json").write_text(json.dumps(dict({"update": "off"}, **config)))
        return {"WL_HOME": str(h)}

    def test_close_reopen_and_replaces(self):
        self.decide("a", "b", "c", "d", "e")                                                      # D1~D5
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "rep", "quote": "q",
                                        "decisions": [{"text": "b2", "replaces": "D2"}]}))        # D6 replaces D2
        self.refused(self.close(ids="D1-D3", label="v1", note=" "), "note가 필요합니다")
        self.refused(self.close(ids="D1-D9", label="v1", note="n"), "작업에 없는 결정")
        self.refused(self.close(ids="1-3", label="v1", note="n"), "close의 ids 형식")
        self.refused(self.close(ids="D0-D2", label="v1", note="n"), "close의 ids 형식")                     # D0은 없다
        self.refused(self.close(label="v1", note="n"), "ids나 artifacts")
        self.refused(self.close(ids="D1", label="a\nb", note="n"), "label은")
        before = len(self.events())
        out = self.ok(self.close(ids="D1-D3", label="v1", note="첫 묶음 주제"))
        self.assertEqual((out["closed"], out["skipped_replaced"], out["count"]), (["D1", "D3"], ["D2"], 2))   # 대체된 D2 자동 제외
        ev = self.events()[-1]
        self.assertEqual((ev["type"], ev["changes"]), ("CHANGE", {"decisions_close": {"label": "v1", "ids": ["D1", "D3"], "note": "첫 묶음 주제"}}))
        self.assertEqual(len(self.events()), before + 1)
        st = self.state()
        self.assertEqual([(x["id"], x.get("closed")) for x in st["decisions"]], [("D1", "v1"), ("D3", "v1"), ("D4", None), ("D5", None), ("D6", None)])
        self.assertEqual([(g["label"], g["ids"], g["count"], g["event"]) for g in st["closed_groups"]], [("v1", ["D1", "D3"], 2, ev["id"])])
        self.refused(self.close(ids="D4", label="v1", note="n"), "이미 닫힌 묶음 라벨입니다: v1")             # 라벨 유일
        out = self.ok(self.close(ids="D3-D4", label="v2", note="둘째"))
        self.assertEqual((out["closed"], out["skipped_closed"]), (["D4"], ["D3"]))                          # 이미 닫힌 D3 제외
        self.refused(self.close(ids="D2-D3", label="v3", note="n"), "닫을 열린 결정·산출물이 없습니다")
        md = (self.d / "works/t/state.md").read_text()
        self.assertIn("## 닫힌 묶음(끝난 하위 작업) — 전문은 show --closed <label>\n- v1 (D1–D3 중 2건, ", md)
        self.assertNotIn("- D1: a", md)
        self.assertIn("- D5: e [U]", md)
        # 닫힌 결정도 replaces 대상: 새 결정은 열려 있고 묶음 줄 건수만 준다
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "rep closed", "quote": "q", "decisions": [{"text": "a2", "replaces": "D1"}]}))
        st = self.state()
        self.assertEqual([(g["label"], g["count"]) for g in st["closed_groups"]], [("v1", 1), ("v2", 1)])
        self.assertIn("- D7: a2 (대체: D1) [U]", (self.d / "works/t/state.md").read_text())
        self.assertIn("- v1 (D1–D3 중 1건, ", (self.d / "works/t/state.md").read_text())
        # reopen --closed: 표시만 복구하고 대체를 되살리지 않는다
        self.refused(run(self.root, "reopen", extra=["--closed", "없음"]), "닫힌 묶음에 없는 라벨입니다")
        self.refused(run(self.root, "reopen", extra=["--closed"]), "reopen --closed <label>")
        out = self.ok(run(self.root, "reopen", extra=["--closed", "v1"]))
        self.assertEqual((out["reopened"], out["decisions"]), ("v1", ["D3"]))
        st = self.state()
        self.assertEqual([x["id"] for x in st["decisions"] if not x.get("closed")], ["D3", "D5", "D6", "D7"])
        self.assertEqual([g["label"] for g in st["closed_groups"]], ["v2"])
        self.assertEqual(self.events()[-1]["changes"], {"decisions_reopen": {"label": "v1"}})
        self.ok(self.close(ids="D3, D5", label="v1", note="범위 정정"))                                        # reopen 뒤 같은 라벨로 다시
        self.ok(run(self.root, "reopen", extra=["--closed", "v1"]))
        self.ok(run(self.root, "reopen", extra=["--closed", "v2"]))
        self.assertNotIn("closed_groups", self.state())                                               # 전부 열면 키 없음
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["ok"], True)
        self.assertEqual(self.index()["works"]["t"]["status"], "ACTIVE")                                # 작업 reopen과 별개

    def test_close_check_exemption_save_and_verify(self):
        self.decide("표는 3열", "제목은 굵게")
        (self.root / "a.md").write_text("표는 3열로 만든다. 제목은 굵게 쓴다.\n")
        self.ok(self.close(ids="D1", label="v1", note="표"))
        out = self.ok(run(self.root, "save", {"type": "RESULT", "summary": "a", "artifacts": [{"path": "a.md"}],
                                              "check": {"D2": "'제목은 굵게 쓴다'"}}))                  # 닫힌 D1은 check 대상 아님
        self.assertNotIn("decisions_changed", out)                                                     # 2.39.0: 결정을 더하지 않은 save
        self.assertEqual(out["open_decisions"], 1)                                                     # 닫힌 D1은 세지 않는다
        self.assertNotIn("decisions", out)
        self.assertEqual(self.events()[-1]["check"], {"D2": "'제목은 굵게 쓴다'"})
        self.ok(run(self.root, "reopen", extra=["--closed", "v1"]))
        self.refused(run(self.root, "save", {"type": "RESULT", "summary": "b", "artifacts": [{"path": "a.md"}],
                                             "check": {"D2": "'제목은 굵게 쓴다'"}}), "산출물 대조 누락: ['D1']")     # 열면 의무 복구
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "b", "artifacts": [{"path": "a.md"}],
                                        "check": {"D1": "'표는 3열로 만든다'", "D2": "'제목은 굵게 쓴다'"}}))
        r = self.ok(run(self.root, "verify", extra=["--all"]))                                          # 닫혀 있던 기간의 save도 통과
        self.assertTrue(r["ok"], r)

    def test_show_closed_three_forms(self):
        self.decide("a", "b", "c")
        self.ok(run(self.root, "save", {"type": "D_AGENT", "summary": "m", "decisions": [{"text": "d"}]}))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "rep", "quote": "q", "decisions": [{"text": "b2", "replaces": "D2"}]}))
        self.ok(self.close(ids="D1, D2, D3", label="v1", note="첫"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "rep3", "quote": "q", "decisions": [{"text": "c2", "replaces": "D3"}]}))
        self.ok(self.close(ids="D4", label="v2", note="둘째"))
        r, out = run(self.root, "show", extra=["--closed"])
        self.assertEqual(r, 0, out)
        self.assertTrue(out.startswith("# 닫힌 묶음 — t · t (2개)\n- v1 (D1–D3 중 1건, "), out)
        self.assertIn("): 첫\n- v2 (D4 중 1건, ", out)
        self.assertNotIn("- D1:", out)                                                                 # 목록만
        r, out = run(self.root, "show", extra=["--closed", "v1"])
        self.assertIn("## v1 — ", out)
        self.assertIn("- D1: a [U]", out)
        self.assertIn("- 닫은 뒤 대체·이관된 결정: D3(E0005) → events.jsonl", out)
        self.assertNotIn("- D4:", out)
        r, out = run(self.root, "show", extra=["--closed", "--all"])
        self.assertIn("- D1: a [U]", out)
        self.assertIn("- D4: d [M]", out)
        self.assertIn("전부 2묶음", out)
        self.refused(run(self.root, "show", extra=["--closed", "v9"]), "닫힌 묶음에 없는 라벨입니다: v9")
        seen = json.loads(session_file(self.root, "codex_s1").read_text())["last_seen"]["t"]
        use(self.root, session="s2")
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "other"}, session="s2"))
        run(self.root, "show", extra=["--closed"])
        self.assertEqual(json.loads(session_file(self.root, "codex_s1").read_text())["last_seen"]["t"], seen)  # 읽기 전용
        r, out = run(self.root, "show")
        self.assertIn("## 닫힌 묶음(끝난 하위 작업)", out)

    def test_close_artifacts_folded_and_not_missing(self):
        self.decide("a")
        for p in (".review/x/r.md", ".review/y/r.md", "runs/m/RESULTS.md", "docs/keep.md"):
            (self.root / p).parent.mkdir(parents=True, exist_ok=True)
            (self.root / p).write_text("본문 a\n")
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "arts", "artifacts": [{"path": p} for p in
                                        (".review/x/r.md", ".review/y/r.md", "runs/m/RESULTS.md", "docs/keep.md")], "check": {"D1": "미반영: x"}}))
        self.refused(self.close(label="arts", note="보고", artifacts=["nothing/*"]), "맞는 산출물이 없습니다")
        out = self.ok(self.close(label="arts", note="보고 폴더", artifacts=[".review/*", "runs/"]))
        self.assertEqual((out["closed"], out["artifacts"]), ([], 3))
        st = self.state()
        self.assertEqual(len(st["artifacts"]), 4)                                                       # state.json에 보존
        self.assertEqual(sorted(a["path"] for a in st["artifacts"] if a.get("closed") == "arts"), [".review/x/r.md", ".review/y/r.md", "runs/m/RESULTS.md"])
        md = (self.d / "works/t/state.md").read_text()
        self.assertIn("## 산출물\n- docs/keep.md sha256:", md)
        self.assertIn("- 닫힘: 폴더 3개·산출물 3개 → show --closed", md)
        self.assertNotIn(".review/x/r.md", md)
        self.assertIn("- arts (결정 없음, 산출물 3개, ", md)
        (self.root / ".review/x/r.md").unlink()
        (self.root / "docs/keep.md").unlink()
        r, out = run(self.root, "show")
        self.assertIn("[Worklog 산출물 없음]", out)
        self.assertIn("docs/keep.md(E0002)", out)
        self.assertNotIn(".review/x/r.md", out)                                                        # 닫힌 산출물은 누락 경고에서 뺀다
        self.assertEqual(json.loads(run(self.root, "verify")[1])["artifacts"]["missing"], [".review/x/r.md(E0002)", "docs/keep.md(E0002)"])
        r, out = run(self.root, "show", extra=["--closed", "arts"])
        self.assertIn("- 산출물 runs/m/RESULTS.md sha256:", out)

    def test_injection_safety_net(self):
        wl = load_wl()
        self.decide("Map: README를 먼저 본다")
        self.decide(*[f"결정 {i} " + "가" * 30 for i in range(2, 31)])                                # D2~D30
        self.ok(self.close(ids="D2-D4", label="v1", note="닫은 묶음"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "c", "quote": "q", "constraints": ["게시 금지"], "waiting": ["답 대기"]}))
        (self.root / "a.bin").write_bytes(b"\x00")                                                    # 비텍스트: check 선택
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "art", "artifacts": [{"path": "a.bin"}]}))
        use(self.root, session="s2")
        def ctx(tool, home, session):
            r, out = hook(self.root, "hook", session=session, tool=tool, env=home)
            self.assertEqual(r, 0, out)
            return json.loads(out)["hookSpecificOutput"]["additionalContext"]
        use(self.root, session="c0", tool="claude")
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "새 사건"}, session="s2"))
        full = ctx("claude", self.home(), "c0")
        self.assertNotIn("[Worklog 생략]", full)                                                       # 상한 아래: 그대로
        self.assertIn("- D30: 결정 30", full)
        self.assertIn("- D5: 결정 5", full)
        lim = len(full) - 100
        for tool, conf, unit in (("claude", {"claude": {"chars": lim}}, f"claude {lim:,}자"),
                                 ("codex", {"codex": {"chars": None, "bytes": len(full.encode()) - 100}}, f"codex {len(full.encode()) - 100:,}B")):
            use(self.root, session=f"{tool}1", tool=tool)
            self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": f"새 {tool}"}, session="s2"))
            text = ctx(tool, self.home(inject_limit=conf), f"{tool}1")
            line = next(x for x in text.splitlines() if x.startswith("[Worklog 생략]"))
            self.assertTrue(line.startswith(f"[Worklog 생략] 주입 상한({unit})을 넘어 오래된 열린 결정 6건(최근 20건만 남김) 생략 → show로 확인 (접은 뒤 "), line)  # 2.39.0: 상한의 90% 이상이라 크기 안내가 붙는다
            self.assertNotIn("- D5: 결정 5", text)                                                       # 오래된 열린 결정부터
            self.assertIn("- D11: 결정 11", text)
            self.assertIn("- D1: Map: README를 먼저 본다", text.split("## 유효 결정")[1])                  # Map 보호(목록에도 남음)
            self.assertIn("\n## 닫힌 묶음(끝난 하위 작업) — 1묶음. 목록은 show --closed, 내용은 show --closed <label>\n- 닫힌 결정도 효력이 있다. 정한 적이 있는지 답하거나 다시 정하기 전에, 묻지 말고 show --closed로 주제 목록을 보고 맞는 묶음을 연다\n", text)  # 닫힌 묶음 두 줄 보호
            self.assertNotIn("- v1 (", text)                                                              # 2.38.0 (U39): 묶음 줄은 없다
            self.assertIn("- C1: 게시 금지", text)
            self.assertIn("- 답 대기", text)
            self.assertIn("## 산출물", text)
            self.assertIn("## 이 세션이 아직 못 본 사건", text)
        # 더 좁으면 산출물 → 못 본 사건 순
        use(self.root, session="c2", tool="claude")
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "새 c2"}, session="s2"))
        text = ctx("claude", self.home(inject_limit={"claude": {"chars": 500}}), "c2")
        last = self.events()[-1]["id"]
        self.assertIn(f"오래된 열린 결정 6건(최근 20건만 남김)·산출물 절(열린 산출물 1개)·못 본 사건 1건({last}) 생략 → show로 확인. "
                      f"생략 후에도 상한 초과({len(text):,}자/500자): 긴 결정을 닫거나(close) config로 상한 조정", text)   # 잔여 초과 안내(F2)
        self.assertNotIn("## 산출물", text)
        self.assertNotIn("## 이 세션이 아직 못 본 사건", text)
        self.assertIn("- C1: 게시 금지", text)
        self.assertIn("\n## 닫힌 묶음(끝난 하위 작업) — 1묶음. 목록은 show --closed, 내용은 show --closed <label>\n- 닫힌 결정도 효력이 있다. 정한 적이 있는지 답하거나 다시 정하기 전에, 묻지 말고 show --closed로 주제 목록을 보고 맞는 묶음을 연다\n", text)  # 끝까지 남는다
        # 꺼짐: 전체, 도구별 끄기, pi는 상한 없음
        for home in (self.home(inject_limit="off"), self.home(inject_limit={"claude": "off"}), self.home(inject_limit={"claude": {"chars": None}})):
            sess = f"off{abs(hash(json.dumps(home)))}"
            use(self.root, session=sess, tool="claude")
            self.assertNotIn("[Worklog 생략]", ctx("claude", dict(home), sess))
        with mock.patch.object(wl, "home_json", return_value={}):
            self.assertEqual(wl.inject_limit("claude"), {"chars": 10000, "bytes": None})
            for tool in ("codex", "agy", "pi", None):                                                  # 2.32.0: 네 도구 모두 10,000자
                self.assertEqual(wl.inject_limit(tool), {"chars": 10000, "bytes": None})
        with mock.patch.object(wl, "home_json", return_value={"inject_limit": {"codex": {"bytes": 0, "chars": 5}}}):
            self.assertEqual(wl.inject_limit("codex"), {"chars": 5, "bytes": None})                   # 0·잘못된 값은 무시
        with mock.patch.object(wl, "home_json", return_value={"inject_limit": {"codex": {"bytes": 10000}}}):
            self.assertEqual(wl.inject_limit("codex"), {"chars": 10000, "bytes": 10000})              # 바이트 단위는 config로 더한다
        self.assertTrue(wl.over_limit("가" * 4, {"chars": None, "bytes": 11}))                          # 바이트: 한글 3B
        self.assertFalse(wl.over_limit("가" * 4, {"chars": 4, "bytes": None}))
        r, out = run(self.root, "show")
        self.assertIn("- D5: 결정 5", out)                                                              # show는 전체
        self.assertNotIn("[Worklog 생략]", out)

    def hook_ctx(self, session, tool="claude", **config):
        r, out = hook(self.root, "hook", session=session, tool=tool, env=self.home(**config))
        self.assertEqual(r, 0, out)
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]

    def unseen_ids(self, session, tool="claude"):
        r, out = run(self.root, "show", session=session, tool=tool, extra=["--json"])
        self.assertEqual(r, 0, out)
        return [e["id"] for e in json.loads(out)["unseen"]]

    def test_safety_net_omitted_unseen_stay_unseen(self):
        """2.30.0 fix (F1): unseen events the safety net leaves out stay unseen — show, show --json, use and the next
        injection list them again; the [Worklog 생략] line names their range. Shown ones are marked seen as before."""
        self.decide(*[f"결정 {i}" for i in range(1, 6)])
        use(self.root, session="s2")
        for sess in ("c0", "c1", "c2"):
            use(self.root, session=sess, tool="claude")
        for i in range(3):
            self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": f"남의 사건 {i}"}, session="s2"))
        ids = [e["id"] for e in self.events()[-3:]]
        tight = {"inject_limit": {"claude": {"chars": 300}}}
        for _ in range(2):                                                                               # 생략 → 읽음 처리 안 함 → 다음 주입도 생략 안내
            text = self.hook_ctx("c0", **tight)
            self.assertIn(f"을 넘어 못 본 사건 3건({ids[0]}~{ids[-1]}) 생략 → show로 확인", text)
            self.assertNotIn("## 이 세션이 아직 못 본 사건", text)
        self.refused(run(self.root, "save", {"type": "CHECKPOINT", "summary": "c0 저장"}, session="c0", tool="claude"),
                     "기록이 바뀌었습니다")                                                              # 안 읽은 채 저장은 신선도 거부(→ show)
        self.assertEqual(self.unseen_ids("c0"), ids)                                                     # show --json이 회수
        self.assertEqual(self.unseen_ids("c0"), [])                                                      # show가 읽음 처리
        self.hook_ctx("c1", **tight)
        r, out = run(self.root, "show", session="c1", tool="claude")
        self.assertIn("## 이 세션이 아직 못 본 사건", out)
        self.assertIn("남의 사건 2", out)
        self.hook_ctx("c2", **tight)
        r, out = use(self.root, session="c2", tool="claude")                                             # use도 같은 last_seen
        self.assertIn("## 이 세션이 아직 못 본 사건", out)
        self.assertIn("남의 사건 0", out)
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "하나 더"}, session="s2"))
        one = self.events()[-1]["id"]
        self.assertIn(f"을 넘어 못 본 사건 1건({one}) 생략", self.hook_ctx("c0", **tight))                       # 한 건이면 범위 대신 id 하나
        text = self.hook_ctx("c0")                                                                       # 상한 아래: 보여 주고 읽음 처리
        self.assertIn("## 이 세션이 아직 못 본 사건", text)
        self.assertEqual(self.unseen_ids("c0"), [])

    def test_safety_net_still_over_notice(self):
        """2.30.0 fix (F2): 20 long open decisions are over the limit with nothing left to omit — the injection says so, with
        the size of the whole output, and keeps the decisions, constraints and waiting."""
        self.decide(*[f"결정 {i} " + "가" * 600 for i in range(1, 21)])
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "c", "quote": "q", "constraints": ["게시 금지"], "waiting": ["답 대기"]}))
        for tool in ("claude", "codex"):                                                                 # 2.32.0: codex도 10,000자
            use(self.root, session=f"{tool}9", tool=tool)
            text = self.hook_ctx(f"{tool}9", tool=tool)
            line = next(x for x in text.splitlines() if x.startswith("[Worklog 생략]"))
            self.assertEqual(line, f"[Worklog 생략] 주입 상한({tool} 10,000자): 생략할 절이 없어 상한 초과({len(text):,}자/10,000자): "
                                   "긴 결정을 닫거나(close) config로 상한 조정")
            self.assertIn("- D1: 결정 1 ", text)                                                         # 20건은 그대로(N 불변)
            self.assertIn("- D20: 결정 20 ", text)
            self.assertIn("- C1: 게시 금지", text)
            self.assertIn("- 답 대기", text)

    def test_closed_display_edges(self):
        """2.30.0 fixes: a group with nothing left closed is folded in state.md·injection and marked in show --closed; with every
        artifact closed the safety net does not report "열린 산출물 0개" and keeps the 닫힘 line; an artifact recorded again after
        its close is named in show --closed."""
        self.decide("a", "b", "c")                                                                       # D1~D3
        self.ok(self.close(ids="D1-D2", label="v1", note="첫 묶음"))
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "rep", "quote": "q",
                                        "decisions": [{"text": "a2", "replaces": "D1"}, {"text": "b2", "replaces": "D2"}]}))
        md = (self.d / "works/t/state.md").read_text()
        self.assertNotIn("- v1 (", md)                                                                   # 0건 묶음은 접는다
        r, out = run(self.root, "show", extra=["--closed"])
        self.assertIn("- v1 (D1–D2 중 0건, ", out)
        self.assertIn(" — 남은 항목 없음(state.md·주입에서는 접힘)", out)
        (self.root / "x").mkdir()
        (self.root / "x/r.bin").write_bytes(b"\x00")
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "art", "artifacts": [{"path": "x/r.bin"}]}))
        self.ok(self.close(label="arts", note="보고", artifacts=["x/*"]))
        use(self.root, session="c0", tool="claude")
        text = self.hook_ctx("c0", inject_limit={"claude": {"chars": 200}})                              # 모든 단계를 거친다
        self.assertNotIn("열린 산출물 0개", text)
        self.assertNotIn("산출물 절", text)
        self.assertIn("- 닫힘: 폴더 1개·산출물 1개 → show --closed", text)
        (self.root / "x/r.bin").write_bytes(b"\x00\x01")
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "art2", "artifacts": [{"path": "x/r.bin"}]}))   # 다시 기록 → 열림
        r, out = run(self.root, "show", extra=["--closed"])
        self.assertIn("  - 닫은 뒤 다시 열린 산출물 1개·다른 묶음으로 닫힌 산출물 0개·옮겨지거나 지워진 산출물 0개 → show --closed arts", out)
        r, out = run(self.root, "show", extra=["--closed", "arts"])
        self.assertIn("- 닫은 뒤 다시 기록돼 열린 산출물(지금 산출물 절에 있음): x/r.bin", out)
        self.assertNotIn("- arts (", (self.d / "works/t/state.md").read_text())                         # 남은 항목 없음 → 접힘
        self.ok(self.close(label="g2", note="다시 닫음", artifacts=["x/r.bin"]))                            # 다시 연 것을 다른 묶음으로 닫기(R1)
        r, out = run(self.root, "show", extra=["--closed", "arts"])
        self.assertIn("- 닫은 뒤 다시 기록돼 다른 묶음에 닫힌 산출물 [g2]: x/r.bin → show --closed g2", out)
        self.assertNotIn("지금 산출물 절에 있음", out)
        r, out = run(self.root, "show", extra=["--closed"])
        self.assertIn("  - 닫은 뒤 다시 열린 산출물 0개·다른 묶음으로 닫힌 산출물 1개·옮겨지거나 지워진 산출물 0개 → show --closed arts", out)
        r, out = run(self.root, "show", extra=["--closed", "g2"])
        self.assertIn("- 산출물 x/r.bin sha256:", out)
        self.assertNotIn("닫은 뒤", out)                                                                 # g2 자신에는 재열림 언급 없음
        self.assertNotIn("- x/r.bin", (self.d / "works/t/state.md").read_text())                       # 산출물 절에도 없음(닫힘 한 줄)

    HINT = ("[Worklog 닫기 후보] 마지막 결과 {e}까지의 하위 작업 결정 {r}({n}건)이 아직 열려 있다. 그 하위 작업이 끝났으면 "
            "다른 일을 하기 전에 \"{r}({n}건)을 <라벨>로 닫을까요? 계속 쓰는 결정은 뺍니다\"를 먼저 묻는다(작업 전체를 완료하라는 요청이면 완료 save를 먼저 한다).")

    def m19b(self, *texts):
        """M19b seed: REQUEST(D1) → D_USER(texts) → RESULT."""
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "요청", "quote": "q", "decisions": [{"text": "4인분"}]}))
        self.ok(run(self.root, "save", {"type": "D_USER", "summary": "결정", "quote": "q", "decisions": [{"text": t} for t in texts]}))
        return self.ok(run(self.root, "save", {"type": "RESULT", "summary": "1차 초안 끝"}))

    def test_close_hint_use_show_injection(self):
        """2.30.0 (U28, M19 C 2안): after the last RESULT/CHECKPOINT with no close after it, use·show·SessionStart name the open
        decisions of that sub-task (after the last REQUEST before it) in one line; state.md, show --json and save results do not."""
        saved = self.m19b("소금 7g", "굽기 20분", "그릇 둘")                                                # D2~D4, E0003
        line = self.HINT.format(e="E0003", r="D2–D4", n=3)
        self.assertNotIn("닫기 후보", json.dumps(saved, ensure_ascii=False))                              # save 결과에는 없다
        out = self.used(use(self.root, session="c0", tool="claude"), "t")
        self.assertIn("\n" + line + "\n# Worklog 현재 상태 — t · t (seq 3, ", out)                                 # use: note 다음, 본문 앞
        r, out = run(self.root, "show")
        self.assertTrue(out.startswith(line + "\n# Worklog 현재 상태 — t · t (seq 3, "), out)
        use(self.root, session="c1", tool="claude")
        ctx = self.hook_ctx("c1")
        self.assertIn("\n## 현재 작업: t · t\n" + line + "\n", ctx)                                         # 현재 작업 줄 바로 아래
        tight = self.hook_ctx("c1", inject_limit={"claude": {"chars": 200}})                              # 안전망이 빼지 않는다
        lines = tight.splitlines()
        omit, cur = next(i for i, x in enumerate(lines) if x.startswith("[Worklog 생략]")), lines.index("## 현재 작업: t · t")
        self.assertLess(omit, cur)                                                                      # 생략 줄은 머리에
        self.assertEqual(lines[cur + 1], line)                                                          # 후보 줄은 현재 작업 줄 바로 다음
        self.assertNotIn("닫기 후보", (self.d / "works/t/state.md").read_text())
        r, out = run(self.root, "show", extra=["--json"])
        self.assertNotIn("닫기 후보", out)
        # close 뒤에는 사라지고, 다음 RESULT·CHECKPOINT 뒤 새 구간만 다시 후보가 된다
        self.ok(self.close(ids="D2-D4", label="1차 초안", note="초안 결정"))
        for out in (run(self.root, "show")[1], self.used(use(self.root, session="c2", tool="claude"), "t"), self.hook_ctx("c2")):
            self.assertNotIn("닫기 후보", out)
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "2차", "quote": "q"}))
        self.ok(run(self.root, "save", {"type": "D_AGENT", "summary": "m", "decisions": [{"text": "사진 한 장"}]}))      # D5
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "2차 중간"}))
        last = self.events()[-1]["id"]
        self.assertIn(self.HINT.format(e=last, r="D5", n=1), run(self.root, "show")[1])                 # 1건은 D5, CHECKPOINT도 결과

    def test_close_hint_conditions(self):
        """2.30.0: each exclusion is checked in the real show and SessionStart output after a positive control in the same ledger
        (so removing the two calls fails here too): no line without a RESULT/CHECKPOINT or without open decisions in the segment;
        Map: and closed ones are not candidates."""
        use(self.root, session="c0", tool="claude")
        def outs():
            return run(self.root, "show")[1], self.hook_ctx("c0")
        def has(line):
            for out in outs():
                self.assertIn(line, out)
        def none():
            for out in outs():
                self.assertNotIn("[Worklog 닫기 후보]", out)
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "요청", "quote": "q", "decisions": [{"text": "4인분"}]}))         # E1 D1
        self.ok(run(self.root, "save", {"type": "D_USER", "summary": "결정", "quote": "q", "decisions": [{"text": "소금 7g"}, {"text": "굽기 20분"}]}))  # E2 D2·D3
        none()                                                                                          # RESULT 없음
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "끝"}))                                  # E3
        has(self.HINT.format(e="E0003", r="D2–D3", n=2))                                                # 양성 대조군
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "다음", "quote": "q", "decisions": [{"text": "그릇 둘"}]}))       # E4 D4
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "끝2"}))                                 # E5
        none()                                                                                          # 구간(REQUEST 뒤~RESULT)에 결정 없음
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "셋째", "quote": "q"}))                  # E6
        self.ok(run(self.root, "save", {"type": "D_USER", "summary": "결정", "quote": "q", "decisions": [
            {"text": "Map: 레시피 카드를 먼저 본다"}, {"text": "사진 한 장"}, {"text": "접시 흰색"}]}))                  # E7 D5(Map)·D6·D7
        self.ok(self.close(ids="D6", label="사진", note="n"))                                              # E8
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "끝3"}))                                 # E9
        has(self.HINT.format(e="E0009", r="D7", n=1))                                                   # Map:·닫힌 결정 제외, 1건 표기
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "넷째", "quote": "q"}))                  # E10
        self.ok(run(self.root, "save", {"type": "D_USER", "summary": "안내", "quote": "q", "decisions": [{"text": "Map: 표를 먼저 본다"}]}))  # E11 D8
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "끝4"}))                                 # E12
        none()                                                                                          # 구간에 Map:만
        wl = load_wl()
        ev = lambda i, t, ds=(), **c: {"id": f"E{i:04d}", "type": t, "changes": dict(c, **({"decisions": [{"text": x} for x in ds]} if ds else {}))}
        events = [ev(1, "REQUEST", ["4인분"]), ev(2, "D_USER", ["Map: 레시피 카드를 먼저 본다", "소금 7g", "굽기 20분", "그릇 둘"]),
                  ev(3, "CHANGE", decisions_close={"label": "g", "ids": ["D5"], "note": "n"}), ev(4, "RESULT")]
        st = {"decisions": [{"id": "D1", "text": "4인분", "event": "E0001"}, {"id": "D2", "text": "Map: 레시피 카드를 먼저 본다", "event": "E0002"},
                            {"id": "D3", "text": "소금 7g", "event": "E0002"}, {"id": "D4", "text": "굽기 20분", "event": "E0002"},
                            {"id": "D5", "text": "그릇 둘", "event": "E0002", "closed": "g"}]}
        self.assertEqual(wl.close_hint(events, st), self.HINT.format(e="E0004", r="D3–D4", n=2))         # Map:·닫힌 결정 제외
        st["decisions"][3]["closed"] = "g"
        self.assertEqual(wl.close_hint(events, st), self.HINT.format(e="E0004", r="D3", n=1))            # 1건 표기
        st["decisions"][2]["closed"] = "g"
        self.assertIsNone(wl.close_hint(events, st))                                                   # Map:만 남음
        self.assertIsNone(wl.close_hint([], {"decisions": []}))

    def test_close_hint_runs_skip_map_between(self):
        """2.30.0: candidates that are not consecutive are named run by run, so a Map:/closed/replaced decision between them is not
        inside the range (D2, D4 — not D2–D4); the question uses the same text."""
        self.m19b("소금 7g", "Map: 레시피 카드를 먼저 본다", "굽기 20분")                                    # D2, D3(Map), D4
        out = run(self.root, "show")[1]
        self.assertIn(self.HINT.format(e="E0003", r="D2, D4", n=2), out)
        self.assertNotIn("D2–D4", out.split("\n")[0])
        wl = load_wl()
        ev = lambda i, t: {"id": f"E{i:04d}", "type": t, "changes": {}}
        st = {"decisions": [{"id": f"D{n}", "text": "x", "event": "E0002", **({"closed": "g"} if n == 4 else {})} for n in (2, 3, 4, 5)]}
        self.assertEqual(wl.close_hint([ev(1, "REQUEST"), ev(2, "D_USER"), ev(3, "RESULT")], st),
                         self.HINT.format(e="E0003", r="D2–D3, D5", n=3))                                  # 닫힌 D4가 가운데

    def test_unseen_summary_length_cap(self):
        self.decide("a")
        use(self.root, session="c0", tool="claude")
        use(self.root, session="s2")
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "가" * 300}, session="s2"))
        r, out = hook(self.root, "hook", session="c0")
        line = json.loads(out)["hookSpecificOutput"]["additionalContext"].split("## 이 세션이 아직 못 본 사건 (seq 2~2)\n")[1].splitlines()[0]
        self.assertTrue(line.endswith(" · " + "가" * load_wl().UNSEEN_SUMMARY_MAX + "…"), line)

    def test_work_list_next_only_without_current_work(self):
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "next_action": "표 만들기"}))
        r, out = hook(self.root, "hook", session="fresh")                                               # NO_CURRENT_WORK
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("| NO_CURRENT_WORK |", ctx)
        self.assertIn("- t · t · ACTIVE · ", ctx)
        self.assertIn(" · 다음: 표 만들기", ctx)
        use(self.root, session="c1", tool="claude")
        r, out = hook(self.root, "hook", session="c1")                                                  # PROVIDED
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("| PROVIDED |", ctx)
        line = next(x for x in ctx.splitlines() if x.startswith("- t · t · ACTIVE · "))
        self.assertNotIn("다음:", line)
        self.assertIn("## 다음 행동\n표 만들기", ctx)                                                       # 현재 작업 절에는 그대로

    def test_path_aliases(self):
        wl = load_wl()
        pre = "/Users/x/Documents/Codex/worklog-control/shared/"
        texts = [f"- {pre}runs/a/ · 1개", f"- {pre}runs/b/ · 2개", f"- {pre}tools/ · 1개", "- /Users/x/rel/one/ · 1개", "- docs/ · 3개"]
        self.assertEqual(wl.path_aliases(texts), [(pre, "«A»/")])
        self.assertEqual(wl.alias_text(texts[0], wl.path_aliases(texts)), "- «A»/runs/a/ · 1개")
        self.assertEqual(wl.path_aliases(["- /a/b/ · 1개", "- docs/ · 1개"]), [])                         # 반복 없으면 별칭 없음
        two = wl.path_aliases(texts + [f"- /Users/y/other/project/{n}/ · 1개" for n in "abc"])
        self.assertEqual([a for _, a in two], ["«A»/", "«B»/"])
        self.assertEqual(two[1][0], "/Users/y/other/project/")
        # 주입: project.md와 산출물 절만, 머리에 별칭 표 한 줄. state.md·show는 그대로
        far = Path(tempfile.mkdtemp()).resolve() / "shared"
        for n in range(17):
            (far / f"runs/r{n}").mkdir(parents=True)
            (far / f"runs/r{n}/R.md").write_text("x")
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "far", "artifacts": [{"path": str(far / f"runs/r{n}/R.md")} for n in range(17)]}))
        (self.d / "project.md").write_text(f"- [P1] 결과는 {far}/runs/에 둔다\n")
        use(self.root, session="c1", tool="claude")
        ctx = json.loads(hook(self.root, "hook", session="c1")[1])["hookSpecificOutput"]["additionalContext"]
        self.assertIn(f"경로 별칭(글자 그대로 바꿔 읽는다): «A»/ = {far}/runs/", ctx)
        self.assertIn("- [최근] «A»/r16/R.md sha256:", ctx)                                                # 2.38.0 (U41): 17개 → 등급 줄, 별칭도 그대로
        self.assertNotIn("«A»/r3/", ctx)                                                                  # 최근 10개 밖(R.md는 17개라 이름만으로 일치하지 않음)
        self.assertIn("- [P1] 결과는 «A»/에 둔다", ctx)
        self.assertIn(f"- {far}/runs/r3/ · 1개", (self.d / "works/t/state.md").read_text())

    def test_find_stub(self):
        home = self.home()
        r, out = run(self.root, "find", extra=["판정기"], env=home)
        self.assertEqual((r, out), (0, "검색 모듈이 없습니다(worklog-global). 옛 근거는 show --closed로 찾습니다.\n"))
        (Path(home["WL_HOME"]) / "modules.json").write_text(json.dumps({"worklog-global": {"version": "0.1.0"}}))
        r, out = run(self.root, "find", extra=["판정기"], env=home)
        self.assertEqual(r, 0)
        self.assertIn("다음 버전", out)
        self.assertNotIn('"ok": false', out)

    def test_old_and_new_tags_legend(self):
        self.ok(run(self.root, "save", {"type": "REQUEST", "summary": "x", "quote": "q", "decisions": [{"text": "a"}], "constraints": ["c"]}))
        self.ok(run(self.root, "save", {"type": "D_AGENT", "summary": "y", "decisions": [{"text": "b"}]}))
        md = (self.d / "works/t/state.md").read_text()
        self.assertIn("## 유효 결정 — [U] 사용자 발언, [M] 모델 판단\n- D1: a [U]\n- D2: b [M]\n", md)
        self.assertIn("## 유지 제약 — [U] 제약은 사용자가 바꾸기 전까지, [M] 제약은 모델이 사유를 적고 해제할 때까지 유지\n- C1: c [U]", md)
        self.assertNotIn("[사용자]", md)
        rules = (WL.parents[1] / "adapters/rules.md").read_text()
        self.assertIn("`[U]`는 사용자 발언(REQUEST·APPROVAL·D_USER), `[M]`은 모델 판단", rules)
        self.assertNotIn("[사용자]", rules)
        self.assertIn("\"<범위>(N건)을 <라벨>로 닫을까요? 계속 쓰는 결정은 뺍니다\"를 한 번 묻고 승인 뒤 `close`를 실행한다", rules)
        self.assertIn("검색 모듈이 있으면 `find`, 없으면 `show --closed <label>`로 찾는다", rules)
        help_ = load_wl().SAVE_HELP
        self.assertIn("reopen --closed <label>", help_)
        self.assertIn("(close로 닫은 결정은 빠진다)", help_)


class Release2310Test(Base):
    """2.31.0: a tool home folder (.claude, .codex, .agents, .gemini, .pi) that is itself a link to a folder outside the install root
    is accepted; a file or subfolder inside it that links out of that folder is still refused."""
    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.real = Path(tempfile.mkdtemp()).resolve() / "claude-home"  # 홈 밖의 실제 도구 홈
        self.real.mkdir()
        (self.home / ".claude").symlink_to(self.real, target_is_directory=True)
        self.wl_home = self.root / "wl_home"
        self.wl_home.mkdir()
        (self.wl_home / "config.json").write_text('{"update": "off"}')
        self.env = dict(clean_env(), HOME=str(self.home), WL_HOME=str(self.wl_home))

    def script(self, path, *argv):
        p = subprocess.run([sys.executable, "-B", str(path), *argv], capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL)
        self.assertIn(p.returncode, (0, 2), p.stderr)
        return p.returncode, json.loads(p.stdout)

    def tree(self, d):
        return sorted(str(p.relative_to(d)) for p in d.rglob("*"))

    def test_user_install_into_linked_tool_home(self):
        code, out = self.script(INST, "--tool", "claude", "--user", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.tree(self.real), [])                                    # dry-run은 쓰지 않는다
        code, out = self.script(INST, "--tool", "claude", "--user")
        self.assertEqual(code, 0, out)
        for rel in ("CLAUDE.md", "settings.json", "skills/worklog/SKILL.md"):
            self.assertTrue((self.real / rel).is_file(), rel)                          # 링크의 실제 폴더 안에 생긴다
        self.assertTrue((self.home / ".claude").is_symlink())                          # 링크는 그대로
        self.assertIn("worklog-shared:begin", (self.real / "CLAUDE.md").read_text())
        code, out = self.script(UNINST, "--user", "--tool", "claude", "--no-backup")  # 제거기도 같은 inside()를 쓴다
        self.assertEqual(code, 0, out)
        self.assertFalse((self.real / "CLAUDE.md").exists())
        self.assertFalse((self.real / "skills/worklog").exists())
        self.assertTrue((self.home / ".claude").is_symlink())

    def test_project_install_into_linked_dot_claude(self):
        proj = self.root / "proj"
        proj.mkdir()
        (proj / ".claude").symlink_to(self.real, target_is_directory=True)
        code, out = self.script(INST, "--tool", "claude", "--root", str(proj))
        self.assertEqual(code, 0, out)
        self.assertTrue((self.real / "settings.local.json").is_file())
        self.assertTrue((self.real / "skills/worklog/SKILL.md").is_file())
        self.assertTrue((proj / "CLAUDE.md").is_file())

    def test_link_inside_linked_tool_home_refused(self):
        elsewhere = Path(tempfile.mkdtemp()).resolve()
        (elsewhere / "CLAUDE.md").write_text("밖의 지침\n")
        (self.real / "CLAUDE.md").symlink_to(elsewhere / "CLAUDE.md")                   # 파일 단위 밖 링크
        code, out = self.script(INST, "--tool", "claude", "--user")
        self.assertEqual(code, 2, out)
        self.assertIn("밖을 가리키는 링크", out["error"])
        self.assertEqual((elsewhere / "CLAUDE.md").read_text(), "밖의 지침\n")
        self.assertEqual(self.tree(self.real), ["CLAUDE.md"])                          # 아무것도 쓰지 않았다
        (self.real / "CLAUDE.md").unlink()
        (self.real / "skills").symlink_to(elsewhere, target_is_directory=True)        # 하위 폴더 단위 밖 링크
        code, out = self.script(INST, "--tool", "claude", "--user")
        self.assertEqual(code, 2, out)
        self.assertIn("밖을 가리키는 링크", out["error"])
        self.assertEqual(self.tree(elsewhere), ["CLAUDE.md"])
        self.assertEqual(self.tree(self.real), ["skills"])
        (self.real / "skills").unlink()
        (self.home / ".claude").unlink()
        (self.home / ".claude").symlink_to(self.root / "missing", target_is_directory=True)  # 끊긴 링크는 거부
        code, out = self.script(INST, "--tool", "claude", "--user")
        self.assertEqual(code, 2, out)
        self.assertIn("밖을 가리키는 링크", out["error"])

    def test_codex_user_install_into_linked_agents(self):
        real = Path(tempfile.mkdtemp()).resolve() / "agents-home"   # 홈 밖의 실제 .agents
        real.mkdir()
        (self.home / ".agents").symlink_to(real, target_is_directory=True)
        code, out = self.script(INST, "--tool", "codex", "--user")
        self.assertEqual(code, 0, out)
        self.assertTrue((real / "skills/worklog/SKILL.md").is_file())               # 링크의 실제 폴더 안에 생긴다
        self.assertTrue((self.home / ".agents").is_symlink())
        code, out = self.script(UNINST, "--user", "--tool", "codex", "--no-backup")
        self.assertEqual(code, 0, out)
        self.assertFalse((real / "skills/worklog").exists())
        elsewhere = Path(tempfile.mkdtemp()).resolve()
        if (real / "skills").exists():  # 제거기가 빈 skills를 이미 치웠을 수 있다
            (real / "skills").rmdir()
        (real / "skills").symlink_to(elsewhere, target_is_directory=True)          # 하위 폴더 단위 밖 링크
        before = self.tree(self.home / ".codex") if (self.home / ".codex").exists() else []
        code, out = self.script(INST, "--tool", "codex", "--user")
        self.assertEqual(code, 2, out)
        self.assertIn("밖을 가리키는 링크", out["error"])
        self.assertEqual(self.tree(elsewhere), [])
        self.assertEqual(self.tree(self.home / ".codex") if (self.home / ".codex").exists() else [], before)  # 아무것도 쓰지 않았다

    def test_link_back_into_root_from_linked_home(self):
        """허용 영역 = 설치 루트 ∪ 링크된 도구 홈의 실제 폴더(astra F1): 루트 안으로 되돌아오는 링크는 통과, 둘 다의 밖은 거부."""
        (self.home / "x.md").write_text("# 루트 안 파일\n")
        (self.real / "CLAUDE.md").symlink_to(self.home / "x.md")                     # 실제 홈 → 루트 안
        (self.home / "other-skills").mkdir()
        (self.real / "skills").symlink_to(self.home / "other-skills", target_is_directory=True)
        code, out = self.script(INST, "--tool", "claude", "--user")
        self.assertEqual(code, 0, out)
        self.assertIn("worklog-shared:begin", (self.home / "x.md").read_text())        # 링크를 따라 루트 안에 썼다
        self.assertTrue((self.home / "other-skills/worklog/SKILL.md").is_file())
        third = Path(tempfile.mkdtemp()).resolve()                                     # 루트 밖이고 실제 홈 밖
        (third / "CLAUDE.md").write_text("제3의 곳\n")
        (self.real / "CLAUDE.md").unlink()
        (self.real / "CLAUDE.md").symlink_to(third / "CLAUDE.md")
        before = self.tree(self.home)
        code, out = self.script(INST, "--tool", "claude", "--user")
        self.assertEqual(code, 2, out)
        self.assertIn("밖을 가리키는 링크", out["error"])
        self.assertEqual((third / "CLAUDE.md").read_text(), "제3의 곳\n")
        self.assertEqual(self.tree(self.home), before)


class Release2320Test(Base):
    """2.32.0: the injection cap is 10,000 characters for every tool, and the installer writes additionalContextLimit 10000 on
    the Codex SessionStart hook only (an older Codex hook without it is rewritten once; one with it stays byte-for-byte)."""
    RETRUST = "Codex: 훅 정의가 바뀌어 /hooks에서 한 번 더 신뢰해야 합니다"
    OTHER = {"type": "command", "command": "echo other", "timeout": 5}

    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.home = self.root / "home"
        for d in (".claude", ".codex", ".gemini/config", ".pi/agent"):
            (self.home / d).mkdir(parents=True)
        self.wl_home = self.root / "wl_home"
        self.wl_home.mkdir()
        (self.wl_home / "config.json").write_text('{"update": "off"}')
        self.env = dict(clean_env(), HOME=str(self.home), WL_HOME=str(self.wl_home))

    def script(self, path, *argv):
        p = subprocess.run([sys.executable, "-B", str(path), *argv], capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL)
        self.assertIn(p.returncode, (0, 2), p.stderr)
        return p.returncode, json.loads(p.stdout)

    def installed(self, *argv):
        code, out = self.script(INST, *argv)
        self.assertEqual(code, 0, out)
        return out

    def handlers(self, path):
        """{event: [handler, …]} of a Claude/Codex hook file (Worklog handlers only)."""
        hooks = json.loads(path.read_text())["hooks"]
        return {e: [h for g in groups for h in g["hooks"] if "core/wl.py" in h["command"]] for e, groups in hooks.items()}

    def test_version_and_limits(self):
        wl = load_wl()
        self.assertIn("\n## 2.32.0 — 2026-10-30\n", (WL.parents[1] / "CHANGELOG.md").read_text())  # VERSION = 첫 제목은 VersionTest가 본다(2.33.0)
        self.assertEqual({t: wl.INJECT_LIMITS[t] for t in wl.INJECT_LIMITS}, {t: {"chars": 10000, "bytes": None} for t in ("claude", "codex", "agy", "pi")})

    def test_limit_field_on_codex_sessionstart_only(self):
        for tool in ("claude", "codex", "agy", "pi"):
            self.installed("--tool", tool, "--user")
        codex = self.handlers(self.home / ".codex/hooks.json")
        self.assertEqual([h.get("additionalContextLimit") for h in codex["SessionStart"]], [10000])
        self.assertEqual(list(codex["SessionStart"][0]), ["type", "command", "timeout", "additionalContextLimit"])
        for event in ("UserPromptSubmit", "Stop"):
            self.assertEqual(len(codex[event]), 1)
            self.assertNotIn("additionalContextLimit", codex[event][0])                            # 다른 두 훅에는 없다
        for path in (self.home / ".claude/settings.json", self.home / ".gemini/config/hooks.json", self.home / ".pi/agent/extensions/worklog.ts"):
            self.assertNotIn("additionalContextLimit", path.read_text(), path)                    # claude·agy·pi에는 없다
        proj = self.root / "proj"
        proj.mkdir()
        self.installed("--tool", "codex", "--root", str(proj))                                    # --root도 같다
        local = self.handlers(proj / ".codex/hooks.json")
        self.assertEqual(local["SessionStart"][0]["additionalContextLimit"], 10000)
        self.assertNotIn("additionalContextLimit", local["Stop"][0])

    def test_old_codex_hook_rewritten_once(self):
        path = self.home / ".codex/hooks.json"
        out = self.installed("--tool", "codex", "--user")
        self.assertNotIn("notes", out)                                                            # 첫 설치: 다음 안내가 /hooks 신뢰를 말한다
        data = json.loads(path.read_text())
        data["hooks"]["Stop"].append({"hooks": [self.OTHER]})                                     # 다른 훅은 유지돼야 한다
        del data["hooks"]["SessionStart"][0]["hooks"][0]["additionalContextLimit"]               # 2.31.0 설치본 흉내
        path.write_text(json.dumps(data, indent=2) + "\n")
        out = self.installed("--tool", "codex", "--user")
        self.assertIn(str(path), out["changed"])                                                  # 필드 없는 옛 훅은 다시 쓴다
        self.assertIn("/hooks", out["next"])                                                      # 재신뢰 안내는 다음 안내에 이미 있다
        self.assertNotIn("notes", out)
        self.assertEqual(self.handlers(path)["SessionStart"][0]["additionalContextLimit"], 10000)
        self.assertIn(self.OTHER, [h for g in json.loads(path.read_text())["hooks"]["Stop"] for h in g["hooks"]])
        before = path.read_bytes()
        out = self.installed("--tool", "codex", "--user")
        self.assertNotIn(str(path), out["changed"])                                               # 10000이면 그대로(바이트 유지)
        self.assertEqual(path.read_bytes(), before)
        data = json.loads(before)
        data["hooks"]["SessionStart"][0]["hooks"][0]["additionalContextLimit"] = 4000             # 다른 값도 다시 쓴다
        path.write_text(json.dumps(data, indent=2) + "\n")
        self.assertIn(str(path), self.installed("--tool", "codex", "--user")["changed"])
        self.assertEqual(self.handlers(path)["SessionStart"][0]["additionalContextLimit"], 10000)
        # 프로젝트 설치: 다음 안내에 /hooks가 없으므로 다시 쓸 때만 notes에 재신뢰 한 줄
        proj = self.root / "proj"
        proj.mkdir()
        local = proj / ".codex/hooks.json"
        out = self.installed("--tool", "codex", "--root", str(proj))
        self.assertNotIn("notes", out)                                                            # 처음 쓴 훅은 "다시 쓴" 것이 아니다
        data = json.loads(local.read_text())
        del data["hooks"]["SessionStart"][0]["hooks"][0]["additionalContextLimit"]
        local.write_text(json.dumps(data, indent=2) + "\n")
        out = self.installed("--tool", "codex", "--root", str(proj), "--dry-run")
        self.assertEqual(out["notes"], [self.RETRUST])
        out = self.installed("--tool", "codex", "--root", str(proj))
        self.assertIn(str(local), out["changed"])
        self.assertEqual(out["notes"], [self.RETRUST])
        out = self.installed("--tool", "codex", "--root", str(proj))
        self.assertNotIn(str(local), out["changed"])
        self.assertNotIn("notes", out)
        claude = self.installed("--tool", "claude", "--root", str(proj))                          # 다른 도구에는 notes가 없다
        self.assertNotIn("notes", claude)

    def test_uninstall_round_trip(self):
        path = self.home / ".codex/hooks.json"
        original = json.dumps({"hooks": {"Stop": [{"hooks": [self.OTHER]}]}}, indent=2) + "\n"
        path.write_text(original)
        self.installed("--tool", "codex", "--user")
        self.assertEqual(self.handlers(path)["SessionStart"][0]["additionalContextLimit"], 10000)
        code, out = self.script(UNINST, "--user", "--tool", "codex", "--no-backup")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(path.read_text()), json.loads(original))                     # 새 필드가 붙은 훅도 지운다
        self.assertNotIn("additionalContextLimit", path.read_text())
        proj = self.root / "proj"
        proj.mkdir()
        self.installed("--tool", "codex", "--root", str(proj))
        code, out = self.script(UNINST, "--root", str(proj), "--tool", "codex", "--keep-records", "--no-backup")
        self.assertEqual(code, 0, out)
        self.assertFalse((proj / ".codex/hooks.json").exists())                                   # 비게 된 파일은 삭제


class Release2330Test(Base):
    """2.33.0 (U31): installer and uninstaller results carry `resolved` ({surface path: real path} for each link on the way, a
    linked tool home once, {} without links); a --root install whose project tool home links out of the project gets a warning
    in `notes`. What is allowed, refused and written is unchanged."""
    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.outside = Path(tempfile.mkdtemp()).resolve()  # 설치 루트 밖
        self.wl_home = self.root / "wl_home"
        self.wl_home.mkdir()
        (self.wl_home / "config.json").write_text('{"update": "off"}')
        self.env = dict(clean_env(), HOME=str(self.home), WL_HOME=str(self.wl_home))

    def script(self, path, *argv):
        p = subprocess.run([sys.executable, "-B", str(path), *argv], capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL)
        self.assertIn(p.returncode, (0, 2), p.stderr)
        return p.returncode, json.loads(p.stdout)

    def link_home(self, base, name):
        real = self.outside / name.strip(".")
        real.mkdir()
        (base / name).symlink_to(real, target_is_directory=True)
        return real

    def warning(self, home, real):
        return f"{home}는 {real}(프로젝트 밖)를 가리키는 링크입니다. 프로젝트 설치가 그 폴더에 씁니다"

    def test_no_links_empty(self):
        for argv in (("--tool", "claude", "--user"), ("--tool", "codex", "--root", str(self.root / "home"))):
            code, out = self.script(INST, *argv)
            self.assertEqual(code, 0, out)
            self.assertEqual(out["resolved"], {})
            self.assertNotIn("notes", out)
        code, out = self.script(UNINST, "--user", "--tool", "claude", "--no-backup")
        self.assertEqual(out["user"]["resolved"], {})

    def test_user_manifest_file_link_kept_after_removal(self):
        real = self.wl_home / "real.json"                                                # install.json 자체가 파일 링크(astra F1)
        real.write_text("{}")
        (self.wl_home / "install.json").symlink_to(real)
        code, out = self.script(INST, "--tool", "claude", "--user")
        self.assertEqual(code, 0, out)
        self.assertEqual(out["resolved"], {str(self.wl_home / "install.json"): str(real)})
        code, out = self.script(UNINST, "--user", "--tool", "claude", "--no-backup")    # 마지막 항목 제거: 링크가 지워진 뒤에도 적힌다
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.lexists(self.wl_home / "install.json"))
        self.assertEqual(out["user"]["resolved"], {str(self.wl_home / "install.json"): str(real)})
        self.assertIn(str(self.wl_home / "install.json"), out["user"]["removed"])

    def test_user_manifest_link_loop_does_not_stop_removal(self):
        code, out = self.script(INST, "--tool", "claude", "--user")                     # astra F2: install.json → install.json
        self.assertEqual(code, 0, out)
        (self.wl_home / "install.json").unlink()
        (self.wl_home / "install.json").symlink_to("install.json")
        code, out = self.script(UNINST, "--user", "--tool", "claude", "--no-backup")
        self.assertEqual(code, 0, out)                                                  # 3.9도 중단하지 않는다(resolve의 Symlink loop)
        self.assertEqual(out["user"]["resolved"], {})                                   # 순환 링크는 적지 않고, 읽지 못한 매니페스트는 전처럼 둔다
        self.assertFalse((self.home / ".claude/CLAUDE.md").exists())
        self.assertTrue(os.path.islink(self.wl_home / "install.json"))
        (self.wl_home / "install.json").unlink()                                       # 순환 링크를 걷고 다시 설치
        code, out = self.script(INST, "--tool", "claude", "--user")                     # astra R2: 없는 중간 경로를 거쳐 자기로 돌아오는 링크
        self.assertEqual(code, 0, out)
        (self.wl_home / "install.json").unlink()
        (self.wl_home / "install.json").symlink_to("missing/../install.json")
        code, out = self.script(UNINST, "--user", "--tool", "claude", "--no-backup")
        self.assertEqual(code, 0, out)                                                  # 비엄격 fallback의 루프도 삼킨다
        self.assertEqual(out["user"]["resolved"], {})
        self.assertFalse((self.home / ".claude/CLAUDE.md").exists())
        spec = importlib.util.spec_from_file_location("install_project_2330", INST)   # 수집 함수 자체: 루프는 {}(3.14 돌연변이 검출)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.resolved_links([str(self.wl_home / "install.json")], [self.root]), {})
        (self.wl_home / "install.json").unlink()
        (self.wl_home / "install.json").symlink_to("install.json")
        self.assertEqual(mod.resolved_links([str(self.wl_home / "install.json")], [self.root]), {})
        (self.wl_home / "install.json").unlink()
        (self.wl_home / "install.json").symlink_to("gone.json")                         # 끊긴 링크는 여전히 대상을 적는다
        self.assertEqual(mod.resolved_links([str(self.wl_home / "install.json")], [self.root]),
                         {str(self.wl_home / "install.json"): str(self.wl_home / "gone.json")})

    def test_user_linked_home_listed_once(self):
        real = self.link_home(self.home, ".codex")
        code, out = self.script(INST, "--tool", "codex", "--user")
        self.assertEqual(code, 0, out)
        self.assertEqual(out["resolved"], {str(self.home / ".codex"): str(real)})       # 파일별이 아니라 홈 하나
        self.assertIn(str(self.home / ".codex/hooks.json"), out["changed"])             # changed는 겉 경로 그대로
        self.assertTrue((real / "hooks.json").is_file())
        self.assertNotIn("notes", out)                                                   # --user에는 링크 경고 없음
        code, out = self.script(UNINST, "--user", "--tool", "codex", "--no-backup")
        self.assertEqual(code, 0, out)
        self.assertEqual(out["user"]["resolved"], {str(self.home / ".codex"): str(real)})
        self.assertNotIn("resolved", out)                                               # 바깥 묶음 키는 그대로

    def test_file_link_and_linked_wl_home(self):
        (self.home / ".claude").mkdir()
        (self.home / "x.md").write_text("# 루트 안\n")
        (self.home / ".claude/CLAUDE.md").symlink_to(self.home / "x.md")                 # 파일 자체가 링크
        real_wl = self.outside / "wl"
        self.wl_home.rename(real_wl)
        self.wl_home.symlink_to(real_wl, target_is_directory=True)                      # WL_HOME이 링크
        code, out = self.script(INST, "--tool", "claude", "--user")
        self.assertEqual(code, 0, out)
        self.assertEqual(out["resolved"], {str(self.home / ".claude/CLAUDE.md"): str(self.home / "x.md"),
                                           str(self.wl_home): str(real_wl)})

    def test_root_link_out_of_project_warns(self):
        proj = self.root / "proj"
        proj.mkdir()
        real = self.link_home(proj, ".codex")
        code, out = self.script(INST, "--tool", "codex", "--root", str(proj))
        self.assertEqual(code, 0, out)                                                  # 거부하지 않는다
        self.assertEqual(out["notes"], [self.warning(proj / ".codex", real)])
        self.assertTrue((real / "hooks.json").is_file())                                # 실제 폴더에 쓴다
        self.assertIn(str(proj / ".codex/hooks.json"), out["changed"])
        self.assertEqual(out["resolved"], {str(proj / ".codex"): str(real)})
        old = json.loads((real / "hooks.json").read_text())                             # 옛 Hook 다시 쓰기: 재신뢰 안내 뒤에 이어 붙인다
        del old["hooks"]["SessionStart"][0]["hooks"][0]["additionalContextLimit"]
        (real / "hooks.json").write_text(json.dumps(old))
        code, out = self.script(INST, "--tool", "codex", "--root", str(proj), "--dry-run")
        self.assertEqual(out["notes"], ["Codex: 훅 정의가 바뀌어 /hooks에서 한 번 더 신뢰해야 합니다", self.warning(proj / ".codex", real)])
        code, out = self.script(UNINST, "--root", str(proj), "--tool", "codex", "--keep-records", "--no-backup")
        self.assertEqual(code, 0, out)
        self.assertEqual(out["projects"][0]["resolved"], {str(proj / ".codex"): str(real)})
        self.assertFalse(any("프로젝트 밖" in n for n in out["projects"][0]["notes"]))  # 제거기는 경고하지 않는다

    def test_root_link_inside_project_no_warning(self):
        proj = self.root / "proj"
        (proj / "inner").mkdir(parents=True)
        (proj / ".claude").symlink_to(proj / "inner", target_is_directory=True)
        code, out = self.script(INST, "--tool", "claude", "--root", str(proj))
        self.assertEqual(code, 0, out)
        self.assertNotIn("notes", out)
        self.assertEqual(out["resolved"], {str(proj / ".claude"): str(proj / "inner")})

    def test_dry_run_has_resolved(self):
        real = self.link_home(self.home, ".claude")
        code, out = self.script(INST, "--tool", "claude", "--user", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertEqual(out["resolved"], {str(self.home / ".claude"): str(real)})
        self.assertEqual(sorted(p.name for p in real.iterdir()), [])                    # dry-run은 쓰지 않는다
        proj = self.root / "proj"
        proj.mkdir()
        preal = self.link_home(proj, ".pi")
        code, out = self.script(INST, "--tool", "pi", "--root", str(proj), "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertEqual(out["resolved"], {str(proj / ".pi"): str(preal)})
        self.assertEqual(out["notes"], [self.warning(proj / ".pi", preal)])
        self.script(INST, "--tool", "claude", "--user")
        code, out = self.script(UNINST, "--user", "--tool", "claude", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertEqual(out["user"]["resolved"], {str(self.home / ".claude"): str(real)})


class Release2340Test(Base):
    """2.34.0: update.py's result carries reinstall_notes (what each reinstall's installer said: notes, next when a hook
    file changed, the error of a refused run), and the installer leaves a Claude/Codex/agy hook file whose
    JSON is already current byte-for-byte (key order, indentation, final newline)."""
    OTHER = {"type": "command", "command": "echo other", "timeout": 5}

    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.home = self.root / "home"
        for d in (".claude", ".codex", ".gemini/config"):
            (self.home / d).mkdir(parents=True)
        self.wl_home = self.root / "wl_home"
        self.wl_home.mkdir()
        (self.wl_home / "config.json").write_text('{"update": "off"}')
        self.env = dict(clean_env(), HOME=str(self.home), WL_HOME=str(self.wl_home))

    def installed(self, *argv):
        p = subprocess.run([sys.executable, "-B", str(INST), *argv], capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def update_module(self):
        spec = importlib.util.spec_from_file_location("upd_2340", WL.parents[1] / "tools" / "update.py")
        upd = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(upd)
        return upd

    def old_codex_hook(self):
        """A 2.31.0-style ~/.codex/hooks.json: current install minus additionalContextLimit."""
        path = self.home / ".codex/hooks.json"
        self.installed("--tool", "codex", "--user")
        data = json.loads(path.read_text())
        del data["hooks"]["SessionStart"][0]["hooks"][0]["additionalContextLimit"]
        path.write_text(json.dumps(data, indent=2) + "\n")
        return path

    def test_reinstall_user_notes_carry_next(self):                                        # (a)
        path = self.old_codex_hook()
        with mock.patch.dict(os.environ, self.env):
            done, notes = self.update_module().reinstall_user()
        self.assertEqual(done, ["codex"])
        self.assertEqual(len(notes), 1, notes)
        self.assertTrue(notes[0].startswith("codex --user: 다음: Codex는 /hooks에서 Hook 3개를 신뢰하고"), notes)
        self.assertEqual(json.loads(path.read_text())["hooks"]["SessionStart"][0]["hooks"][0]["additionalContextLimit"], 10000)

    def test_reinstall_notes_empty_when_nothing_changed(self):                            # (b)
        self.installed("--tool", "codex", "--user")
        self.installed("--tool", "claude", "--user")
        before = (self.home / ".codex/hooks.json").read_bytes()
        with mock.patch.dict(os.environ, self.env):
            self.assertEqual(self.update_module().reinstall_user(), (["codex", "claude"], []))  # 매니페스트만 다시 썼다
        self.assertEqual((self.home / ".codex/hooks.json").read_bytes(), before)

    def test_reinstall_notes_empty_when_only_rules_block_changed(self):                   # (b2) 실제 갱신: 블록의 버전만 옛것
        self.installed("--tool", "codex", "--user")
        version = load_wl().VERSION
        rules = self.home / ".codex/AGENTS.md"
        self.assertIn(f"worklog core {version}", rules.read_text())
        rules.write_text(rules.read_text().replace(f"worklog core {version}", "worklog core 2.33.0"))
        before = (self.home / ".codex/hooks.json").read_bytes()
        with mock.patch.dict(os.environ, self.env):
            self.assertEqual(self.update_module().reinstall_user(), (["codex"], []))  # 블록은 다시 썼지만 Hook은 그대로 → next 없음
        self.assertIn(f"worklog core {version}", rules.read_text())
        self.assertEqual((self.home / ".codex/hooks.json").read_bytes(), before)

    def test_refused_reinstall_reports_error(self):                                        # (c)
        proj = self.root / "proj"
        real = self.root / "real_worklog"
        real.mkdir()
        (real / "install.json").write_text(json.dumps({"claude": {"version": "0"}}))
        proj.mkdir()
        (proj / ".worklog").symlink_to(real, target_is_directory=True)
        with mock.patch.dict(os.environ, self.env):
            done, notes = self.update_module().reinstall(proj)
        self.assertEqual(done, [])
        self.assertEqual(len(notes), 1, notes)
        self.assertTrue(notes[0].startswith(f"claude --root {proj}: "), notes)
        self.assertIn("심볼릭 링크", notes[0])
        self.assertFalse((proj / "CLAUDE.md").exists())

    def test_main_prints_reinstall_notes(self):                                            # (d)
        self.old_codex_hook()
        proj = self.root / "proj"
        real = self.root / "real_worklog"
        real.mkdir()
        (real / "install.json").write_text(json.dumps({"claude": {"version": "0"}}))
        proj.mkdir()
        (proj / ".worklog").symlink_to(real, target_is_directory=True)
        with mock.patch.dict(os.environ, self.env):
            upd = self.update_module()
            cache_file = upd.CACHE
            outputs = {}
            for action in ("apply", "rollback", "check"):
                with mock.patch.object(upd, "check", return_value={"current": "2.33.0"}), \
                        mock.patch.object(upd, "read_json", side_effect=lambda p, real_read=upd.read_json: {"current": "2.33.0"} if p == upd.CACHE else real_read(p)), \
                        mock.patch.object(upd, "apply", side_effect=lambda c: dict(c, current="2.34.0")), \
                        mock.patch.object(upd, "rollback", side_effect=lambda c: dict(c, current="2.32.0")), \
                        mock.patch.object(sys, "argv", ["update.py", action, "--root", str(proj)]), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    upd.main()
                outputs[action] = json.loads(out.getvalue())
        apply_out = outputs["apply"]
        self.assertEqual(apply_out["reinstalled_user"], ["codex"])
        self.assertEqual(apply_out["reinstalled"], [])
        self.assertEqual([n.split(": ", 1)[0] for n in apply_out["reinstall_notes"]], ["codex --user", f"claude --root {proj}"])
        self.assertEqual(outputs["rollback"]["reinstall_notes"], [outputs["apply"]["reinstall_notes"][1]])  # 훅은 이미 현재: 거부 사유만
        self.assertNotIn("reinstall_notes", outputs["check"])                                  # 재설치가 돌지 않으면 키도 없다
        self.assertFalse(cache_file.exists())                                                   # 캐시 파일에는 쓰지 않는다(check·apply를 막았다)

    def assert_kept(self, tool, path, text):
        path.write_text(text)
        out = self.installed("--tool", tool, "--user", "--dry-run")
        self.assertNotIn(str(path), out["changed"])
        out = self.installed("--tool", tool, "--user")
        self.assertNotIn(str(path), out["changed"])
        self.assertNotIn("notes", out)
        self.assertEqual(path.read_text(), text)

    def test_codex_hooks_without_final_newline_kept(self):                                 # (e)
        path = self.home / ".codex/hooks.json"
        self.installed("--tool", "codex", "--user")
        self.assert_kept("codex", path, path.read_text().rstrip("\n"))

    def test_codex_hooks_reordered_kept(self):                                             # (f)
        path = self.home / ".codex/hooks.json"
        data = {"hooks": {"Stop": [{"hooks": [self.OTHER]}]}, "other": {"b": 1, "a": "한글"}}
        path.write_text(json.dumps(data))
        self.installed("--tool", "codex", "--user")
        self.assert_kept("codex", path, json.dumps(json.loads(path.read_text()), sort_keys=True, indent=4))

    def test_type_or_duplicate_key_change_still_rewritten(self):                           # (g) 보강: 의미 비교가 1.0·true·중복 키를 같게 보지 않는다
        path = self.home / ".codex/hooks.json"
        self.installed("--tool", "codex", "--user")
        current = path.read_text()
        for broken in (current.replace('"additionalContextLimit": 10000', '"additionalContextLimit": 10000.0'),
                       current.replace('"timeout": 10', '"timeout": true', 1),
                       current.replace('{\n  "hooks"', '{\n  "hooks": {},\n  "hooks"', 1)):
            self.assertNotEqual(broken, current)
            path.write_text(broken)
            out = self.installed("--tool", "codex", "--user", "--dry-run")
            self.assertIn(str(path), out["changed"], broken[:120])
        self.installed("--tool", "codex", "--user")
        self.assertEqual(path.read_text(), current)

    def test_claude_and_agy_without_final_newline_kept(self):                              # (h)
        claude = self.home / ".claude/settings.json"
        claude.write_text(json.dumps({"permissions": {"allow": ["Bash(ls)"]}}))
        self.installed("--tool", "claude", "--user")
        self.assert_kept("claude", claude, json.dumps(json.loads(claude.read_text()), sort_keys=True))
        agy = self.home / ".gemini/config/hooks.json"
        self.installed("--tool", "agy", "--user")
        self.assert_kept("agy", agy, agy.read_text().rstrip("\n"))


def old_core(tag="v2.34.0"):
    """`git show <tag>:core/wl.py` in a new temporary folder (its own core/ so the old core finds nothing of this tree), or None."""
    try:
        p = subprocess.run(["git", "-C", str(WL.parents[1]), "show", f"{tag}:core/wl.py"], capture_output=True)
    except OSError:
        return None
    if p.returncode or not p.stdout:
        return None
    dest = Path(tempfile.mkdtemp()) / "core"
    dest.mkdir()
    (dest / "wl.py").write_bytes(p.stdout)
    return dest / "wl.py"


class Release2350Test(Base):
    """2.35.0 (U23): save tasks (next number, given keys only, after references and cycles), the computed blocked/ready flag and
    source, the '## 할 일' section and state.json tasks, show --json, verify, reassign (move, renumber, boundary, touched, --new,
    re-run), the injection safety-net step, the two rule lines, and the 2.34.0 reader on a ledger with tasks."""
    TASK_RULE = ("- 할 일은 save의 `tasks`에 적는다(`T#`은 다음 번호, 선행 `after`는 같은 작업 안에서만). 미룬 일: 기다릴 할 일이 있으면 `after`, "
                 "없으면 `deferred`, 안 할 일은 `cancelled`. 끝난 일은 `done`.")
    MOVE_RULE = ("- 작업을 다른 프로젝트로 옮기면 새 작업 첫 save에 남은 할 일을 다시 적고 옛 작업의 남은 할 일은 `cancelled`로 바꾸며, "
                 "두 작업의 summary에 서로를 가리키는 포인터(`worklog:<프로젝트>/<작업>#E…`)를 적는다.")  # 2.36.0: 어느 summary인지 명시(M22)

    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.d = self.root / ".worklog"
        self.wl = load_wl()
        self.ok(new_work(self.root, "t"))
        self.n = 0

    def save(self, tasks=None, kind="REQUEST", session="s1", **extra):
        self.n += 1
        p = dict({"type": kind, "summary": f"s{self.n}"}, **extra)
        if kind in ("REQUEST", "APPROVAL", "D_USER"):
            p.setdefault("quote", "q")
        if tasks is not None:
            p["tasks"] = tasks
        return run(self.root, "save", p, session=session)

    def state(self, wid="t"):
        return json.loads((self.d / "works" / wid / "state.json").read_text())

    def events(self, wid="t"):
        return [json.loads(x) for x in (self.d / "works" / wid / "events.jsonl").read_text().splitlines()]

    def md(self, wid="t"):
        return (self.d / "works" / wid / "state.md").read_text()

    def section(self, wid="t"):
        md = self.md(wid)
        return md.split("\n## 할 일\n", 1)[1].split("\n\n", 1)[0].split("\n") if "\n## 할 일\n" in md else None

    def home(self, **config):
        h = Path(tempfile.mkdtemp())
        (h / "config.json").write_text(json.dumps(dict({"update": "off"}, **config)))
        return {"WL_HOME": str(h)}

    def ledgers(self):
        return {p.name: (p / "events.jsonl").read_bytes() for p in sorted((self.d / "works").iterdir()) if (p / "events.jsonl").exists()}

    # (a)
    def test_next_number_required(self):
        self.refused(self.save([{"id": "T2", "text": "x"}]), "새 할 일은 다음 번호 T1여야 합니다")
        self.refused(self.save([{"id": "T2", "text": "x"}, {"id": "T1", "text": "y"}]), "다음 번호 T1")   # 적힌 순서대로
        self.assertFalse((self.d / "works/t/events.jsonl").exists())                                 # 거부: 원장 없음
        self.ok(self.save([{"id": "T1", "text": "a"}, {"id": "T2", "text": "b"}]))                  # 같은 save 안 연속
        before = self.ledgers()
        self.refused(self.save([{"id": "T4", "text": "x"}]), "다음 번호 T3여야 합니다(현재 최대 T2")
        self.refused(self.save([{"id": "T3", "text": "x"}, {"id": "T5", "text": "y"}]), "다음 번호 T4")  # 한 항목이 틀리면 전체 거부
        self.refused(self.save([{"id": "T3"}]), "바꿀 키가 없습니다")
        self.refused(self.save([{"id": "T3", "status": "open"}]), "새 할 일에는 text가 필요합니다")
        self.refused(self.save([{"id": "T0", "text": "x"}]), "tasks는")
        self.refused(self.save([{"id": "T3", "text": "x"}, {"id": "T3", "status": "done"}]), "같은 번호가 한 save에 두 번")
        self.assertEqual(self.ledgers(), before)
        self.ok(self.save([{"id": "T3", "text": "c"}]))
        self.assertEqual([t["id"] for t in self.state()["tasks"]], ["T1", "T2", "T3"])

    # (b)
    def test_update_changes_given_keys_only(self):
        self.ok(self.save([{"id": "T1", "text": "초안 [M]", "done_when": "3장까지"}, {"id": "T2", "text": "검토", "after": ["T1"]}]))
        first = self.events()[-1]
        self.assertEqual(first["changes"]["tasks"][0], {"id": "T1", "text": "초안", "done_when": "3장까지"})  # 정규화(출처 태그 제거)
        self.ok(self.save([{"id": "T1", "status": "done"}], kind="RESULT"))
        t1, t2 = self.state()["tasks"]
        self.assertEqual(t1, {"id": "T1", "text": "초안", "after": [], "done_when": "3장까지", "status": "done", "source": "user",
                              "created": "E0001", "updated": "E0002"})
        self.assertEqual(self.events()[-1]["changes"], {"tasks": [{"id": "T1", "status": "done"}]})
        self.ok(self.save([{"id": "T2", "after": [], "done_when": "표 완성"}, {"id": "T1", "done_when": ""}], kind="RESULT"))
        t1, t2 = self.state()["tasks"]
        self.assertEqual((t1["text"], t1["done_when"], t1["status"]), ("초안", None, "done"))
        self.assertEqual((t2["text"], t2["after"], t2["done_when"], t2["status"]), ("검토", [], "표 완성", "open"))
        self.refused(self.save([{"id": "T1", "priority": 1}]), "알 수 없는 키 ['priority']")
        self.refused(self.save([{"id": "T1", "status": "blocked"}]), "status는 open·done·cancelled·deferred")
        self.refused(self.save([{"id": "T1", "text": ""}]), "text는 비어 있지 않은 문자열")
        self.refused(self.save([{"id": "T1", "after": "T2"}]), "after는")
        self.refused(self.save({"id": "T1"}), "tasks는")
        self.ok(self.save([], kind="CHECKPOINT"))
        self.assertNotIn("tasks", self.events()[-1]["changes"])                                    # [] → 사건에 키 없음

    # (c)
    def test_after_missing_or_self_refused(self):
        self.ok(self.save([{"id": "T1", "text": "a"}]))
        before = self.ledgers()
        self.refused(self.save([{"id": "T2", "text": "b", "after": ["T9"]}]), "T2의 after T9: 이 작업에 없는 할 일입니다")
        self.refused(self.save([{"id": "T2", "text": "b", "after": ["T2"]}]), "T2의 after에 자기 자신이 있습니다")
        self.refused(self.save([{"id": "T1", "after": ["T1"]}]), "T1의 after에 자기 자신")
        self.assertEqual(self.ledgers(), before)

    # (d)
    def test_cycle_refused(self):
        self.ok(self.save([{"id": "T1", "text": "a"}, {"id": "T2", "text": "b", "after": ["T1"]}]))
        before = self.ledgers()
        self.refused(self.save([{"id": "T1", "after": ["T2"]}]), "after가 순환합니다: T1 → T2 → T1")
        self.refused(self.save([{"id": "T3", "text": "c", "after": ["T4"]}, {"id": "T4", "text": "d", "after": ["T3"]}]),
                     "after가 순환합니다: T3 → T4 → T3")                                               # 같은 save의 새 번호끼리
        self.refused(self.save([{"id": "T3", "text": "c", "after": ["T2"]}, {"id": "T1", "after": ["T3"]}]), "순환")  # 새 번호와 기존 번호
        self.assertEqual(self.ledgers(), before)
        self.ok(self.save([{"id": "T3", "text": "c", "after": ["T4"]}, {"id": "T4", "text": "d", "after": ["T2"]}]))  # 앞 번호가 뒤 새 번호를 기다림
        self.assertEqual(self.state()["tasks"][2]["after"], ["T4"])

    # (e)
    def test_blocked_and_ready_computed(self):
        self.ok(self.save([{"id": "T1", "text": "a"}, {"id": "T2", "text": "b", "status": "deferred"},
                           {"id": "T3", "text": "c", "after": ["T1", "T2"]}]))
        self.assertEqual(self.section()[2], "- T3 [open·막힘(T1, T2)] c [U]")
        self.ok(self.save([{"id": "T1", "status": "done"}], kind="RESULT"))
        self.assertIn("- T3 [open·막힘(T2)] c [U]", self.section())                                  # deferred 선행도 막는다
        self.ok(self.save([{"id": "T2", "status": "cancelled"}], kind="RESULT"))
        self.assertIn("- T3 [open·시작 가능] c [U]", self.section())                                  # 선행이 모두 done·cancelled
        self.assertNotIn("blocked", json.dumps(self.state()["tasks"]))                              # 계산만, 저장하지 않는다

    # (f)
    def ledger_without_tasks(self):
        (self.root / "r.md").write_text("결과 본문입니다\n")
        self.ok(self.save(decisions=[{"text": "3장까지"}], constraints=["게시 금지"], waiting=["답 대기"]))
        self.ok(self.save(kind="RESULT", artifacts=[{"path": "r.md"}], check={"D1": "미반영: 시험", "C1": "미반영: 시험"}))
        self.ok(self.save([], kind="CHECKPOINT", next_action="다음"))

    def test_projection_bytes_match_2340_without_tasks(self):
        old = old_core()
        if not old:
            self.skipTest("git show v2.34.0:core/wl.py 불가")
        self.ledger_without_tasks()
        spec = importlib.util.spec_from_file_location("wl_2340", old)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        st = mod.fold(self.events())[0]                                                             # 할 일 없는 원장: 2.34.0과 바이트 동일
        self.assertEqual((self.d / "works/t/state.json").read_text(), json.dumps(st, ensure_ascii=False, indent=1) + "\n")
        self.assertEqual(self.md(), mod.render(st, "t", "t"))

    def test_section_shape_and_order(self):
        self.ledger_without_tasks()
        self.assertNotIn("## 할 일", self.md())
        self.assertNotIn("tasks", self.state())
        self.ok(self.save([{"id": "T1", "text": "끝낸 일", "done_when": "표 완성"}, {"id": "T2", "text": "미룬 일", "status": "deferred"},
                           {"id": "T3", "text": "다음 일", "after": ["T1"]}, {"id": "T4", "text": "안 할 일", "status": "cancelled"},
                           {"id": "T5", "text": "기다리는 일", "after": ["T3"]}]))
        self.ok(self.save([{"id": "T1", "status": "done"}], kind="RESULT"))
        self.assertEqual(self.section(), ["- T2 [deferred] 미룬 일 [U]", "- T3 [open·시작 가능] 다음 일 [U]", "- T5 [open·막힘(T3)] 기다리는 일 [U]",
                                          "- T1 [done] 끝낸 일 — 표 완성 [U]", "- T4 [cancelled] 안 할 일 [U]"])
        md = self.md()
        self.assertLess(md.index("## 유지 제약"), md.index("## 할 일"))
        self.assertLess(md.index("## 할 일"), md.index("## 대기"))
        self.assertTrue(md.split("## 할 일")[0].endswith("- C1: 게시 금지 [U]\n\n"))
        self.assertEqual(self.ok(run(self.root, "verify"))["ok"], True)

    # (g)
    def test_show_json_has_tasks(self):
        self.ok(self.save([{"id": "T1", "text": "a"}]))
        r, out = run(self.root, "show", extra=["--json"])
        self.assertEqual(r, 0, out)
        self.assertEqual(json.loads(out)["state"]["tasks"], self.state()["tasks"])
        r, out = run(self.root, "show")
        self.assertIn("## 할 일\n- T1 [open·시작 가능] a [U]\n", out)

    # (h)
    def test_source_from_creating_event(self):
        self.ok(self.save([{"id": "T1", "text": "사용자 일"}]))
        self.ok(self.save([{"id": "T2", "text": "모델 일"}], kind="RESULT"))
        self.ok(self.save([{"id": "T2", "text": "모델 일 고침"}, {"id": "T1", "status": "done"}], kind="D_USER"))  # 갱신은 출처를 바꾸지 않는다
        self.assertEqual([(t["id"], t["source"]) for t in self.state()["tasks"]], [("T1", "user"), ("T2", "model")])
        self.assertIn("- T2 [open·시작 가능] 모델 일 고침 [M]", self.section())
        self.refused(self.save([{"id": "T3", "text": "x", "source": "user"}]), "알 수 없는 키 ['source']")

    def two_works(self):
        """b: T1, T2 (b's own). a (current): E0001 T1, E0002 T2·T3 (T3 after T2), E0003 T4."""
        self.ok(new_work(self.root, "b"))
        self.ok(self.save([{"id": "T1", "text": "b1"}, {"id": "T2", "text": "b2"}]))
        self.used(use(self.root, "t"), "t")
        self.ok(self.save([{"id": "T1", "text": "남을 일"}]))
        self.ok(self.save([{"id": "T2", "text": "옮길 일", "done_when": "초안"}, {"id": "T3", "text": "옮길 다음", "after": ["T2"], "status": "deferred"}]))
        self.ok(self.save([{"id": "T4", "text": "남을 둘"}], kind="RESULT"))

    # (i)
    def test_reassign_moves_and_renumbers(self):
        self.two_works()
        out = self.ok(run(self.root, "reassign", extra=["t", "b", "--events", "E0002", "--quote", "b야"]))
        self.assertEqual(out["tasks_moved"], {"T2": "T3", "T3": "T4"})
        self.assertNotIn("tasks_touched", out)
        self.assertNotIn("tasks_left", out)
        self.assertNotIn("notice", out)
        self.assertEqual([(t["id"], t["text"], t["after"], t["done_when"], t["status"], t["source"]) for t in self.state("b")["tasks"]],
                         [("T1", "b1", [], None, "open", "user"), ("T2", "b2", [], None, "open", "user"),
                          ("T3", "옮길 일", [], "초안", "open", "user"), ("T4", "옮길 다음", ["T3"], None, "deferred", "user")])
        self.assertEqual([(t["id"], t["status"]) for t in self.state("t")["tasks"]], [("T1", "open"), ("T2", "cancelled"), ("T3", "cancelled"), ("T4", "open")])
        self.assertEqual(self.events("t")[-1]["changes"]["tasks"], [{"id": "T2", "status": "cancelled"}, {"id": "T3", "status": "cancelled"}])
        self.assertIn("- T3 [open·시작 가능] 옮길 일 — 초안 [U]", self.section("b"))
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["ok"], True)
        self.refused(run(self.root, "reassign", extra=["t", "b", "--events", "E0002", "--quote", "b야"]), "이미 옮겼습니다")
        self.assertEqual(len(self.state("b")["tasks"]), 4)

    def test_reassign_partial_rerun_moves_tasks_once(self):                                    # (i) partial
        self.two_works()
        real, calls = self.wl.commit, [0]
        def commit(*a, **kw):  # b(맞는 작업)는 쓰고 t(잘못된 작업)에서 실패
            calls[0] += 1
            if calls[0] == 2:
                raise OSError("commit 실패(시험)")
            return real(*a, **kw)
        buf, code = io.StringIO(), 0
        with mock.patch("sys.stdout", buf), mock.patch.object(self.wl, "commit", commit):
            try:
                self.wl.cmd_reassign(Namespace(arg="t", arg2="b", events="E0002", quote="b야", root=str(self.root), tool="codex", session="s1"))
            except SystemExit as e:
                code = e.code
        res = json.loads(buf.getvalue())
        self.assertEqual((code, res["partial"], res["done"]), (2, True, ["refiled", "refiled_state"]), res)
        self.assertEqual(len(self.state("b")["tasks"]), 4)
        out = self.ok(run(self.root, "reassign", extra=["t", "b", "--events", "E0002", "--quote", "b야"]))
        self.assertEqual((out["tasks_moved"], out["resumed"]), ({"T2": "T3", "T3": "T4"}, ["refiled", "refiled_state"]))
        self.assertNotIn("tasks_left", out)                                                       # 새 코어 partial: 다 옮겼다
        self.assertNotIn("notice", out)
        self.assertEqual(len(self.state("b")["tasks"]), 4)                                         # 두 번 옮기지 않는다
        self.assertEqual([e["type"] for e in self.events("b")].count("CORRECTION"), 1)
        self.assertEqual([t["status"] for t in self.state("t")["tasks"]], ["open", "cancelled", "cancelled", "open"])
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["ok"], True)

    def test_reassign_resumes_older_core_partial_reports_tasks_left(self):              # (i) 2.34.0 partial(F1)
        old = old_core()
        if not old:
            self.skipTest("git show v2.34.0:core/wl.py 불가")
        self.ok(new_work(self.root, "b"))
        self.used(use(self.root, "t"), "t")
        self.ok(self.save([{"id": "T1", "text": "옮길 일", "status": "done"}, {"id": "T2", "text": "옮길 둘"}], decisions=[{"text": "3장까지"}]))
        spec = importlib.util.spec_from_file_location("wl_2340_partial", old)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        real, calls = mod.commit, [0]
        def commit(*a, **kw):  # 옛 코어: b(맞는 작업)는 쓰고 t(잘못된 작업)에서 실패
            calls[0] += 1
            if calls[0] == 2:
                raise OSError("commit 실패(시험)")
            return real(*a, **kw)
        buf, code = io.StringIO(), 0
        with mock.patch("sys.stdout", buf), mock.patch.object(mod, "commit", commit):
            try:
                mod.cmd_reassign(Namespace(arg="t", arg2="b", events="E0001", quote="b야", root=str(self.root), tool="codex", session="s1"))
            except SystemExit as e:
                code = e.code
        res = json.loads(buf.getvalue())
        self.assertEqual((code, res["partial"], res["done"]), (2, True, ["refiled", "refiled_state"]), res)
        self.assertNotIn("tasks", self.events("b")[-1]["changes"])                                  # 옛 코어의 ⒜에는 할 일이 없다
        out = self.ok(run(self.root, "reassign", extra=["t", "b", "--events", "E0001", "--quote", "b야"]))
        self.assertEqual((out["resumed"], out["tasks_left"]), (["refiled", "refiled_state"], ["T1", "T2"]))
        self.assertEqual(out["notice"], "옮기지 않은 할 일: T1, T2(옛 코어가 시작한 reassign을 이어서 끝냄). "
                                        "맞는 작업 b에 save의 tasks로 다시 적은 뒤 잘못된 작업 t의 그 할 일을 cancelled로 바꾸세요.")
        self.assertNotIn("tasks_moved", out)
        self.assertNotIn("tasks", self.state("b"))
        self.assertEqual([(t["id"], t["status"]) for t in self.state("t")["tasks"]], [("T1", "done"), ("T2", "open")])  # 그대로 남는다
        self.assertNotIn("tasks", self.events("t")[-1]["changes"])
        self.assertEqual([x["text"] for x in self.state("b")["decisions"]], ["3장까지"])              # 결정 이동은 전과 같다
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["ok"], True)

    # (j)
    def test_reassign_refuses_after_across_boundary(self):
        self.ok(self.save([{"id": "T1", "text": "남을 일"}]))
        self.ok(self.save([{"id": "T2", "text": "옮길 일", "after": ["T1"]}]))
        self.ok(new_work(self.root, "b"))
        self.used(use(self.root, "t"), "t")
        before = self.ledgers()
        self.refused(run(self.root, "reassign", extra=["t", "b", "--events", "E0002", "--quote", "b야"]),
                     "옮기는 할 일과 남는 할 일 사이에 after가 걸려 있습니다: T2 after T1")
        self.refused(run(self.root, "reassign", extra=["t", "--new", "새 곳", "--events", "E0002", "--quote", "새 곳", "--force"]), "T2 after T1")
        self.assertNotIn("sae-gos", self.index()["works"])
        self.assertEqual(sorted(self.index()["works"]), ["b", "t"])                               # --new도 작업을 만들기 전에 거부
        self.ok(self.save([{"id": "T2", "after": []}, {"id": "T1", "after": ["T2"]}], kind="RESULT"))  # 반대 방향: 남는 T1이 옮기는 T2를 기다림
        before = self.ledgers()
        self.refused(run(self.root, "reassign", extra=["t", "b", "--events", "E0002", "--quote", "b야"]), "T1 after T2")
        self.assertEqual(self.ledgers(), before)

    # (k)
    def test_reassign_touched_tasks_kept_and_rewritten(self):
        self.ok(self.save([{"id": "T1", "text": "먼저 만든 일"}]))
        self.ok(self.save([{"id": "T1", "status": "deferred", "done_when": "답 받음"}, {"id": "T2", "text": "옮길 일"}]))
        self.ok(self.save([{"id": "T1", "status": "open"}], kind="RESULT"))                         # 범위 뒤 갱신: 지금 값이 open
        self.ok(new_work(self.root, "b"))
        self.used(use(self.root, "t"), "t")
        out = self.ok(run(self.root, "reassign", extra=["t", "b", "--events", "E0002", "--quote", "b야"]))
        self.assertEqual((out["tasks_moved"], out["tasks_touched"]), ({"T2": "T1"}, ["T1"]))
        self.assertEqual(self.events("t")[-1]["changes"]["tasks"],
                         [{"id": "T2", "status": "cancelled"}, {"id": "T1", "done_when": "답 받음", "status": "open"}])  # 키 순서 TASK_KEYS, 지금 값
        self.assertEqual([t["id"] for t in self.state("b")["tasks"]], ["T1"])
        self.assertEqual(self.state("b")["tasks"][0]["text"], "옮길 일")                             # 맞는 작업에는 갱신 항목이 없다
        self.assertEqual([x["id"] for x in self.events("b")[-1]["changes"]["tasks"]], ["T1"])
        t1 = self.state("t")["tasks"][0]
        self.assertEqual((t1["text"], t1["status"], t1["done_when"]), ("먼저 만든 일", "open", "답 받음"))
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["ok"], True)

    # (l)
    def test_reassign_new_numbers_from_t1(self):
        self.ok(self.save([{"id": "T1", "text": "남을 일"}]))
        self.ok(self.save([{"id": "T2", "text": "옮길 일"}, {"id": "T3", "text": "옮길 둘", "after": ["T2"]}]))
        out = self.ok(run(self.root, "reassign", extra=["t", "--new", "guide", "--events", "E0002", "--quote", "새 작업이야", "--force"]))
        self.assertEqual((out["created"], out["tasks_moved"]), ("guide", {"T2": "T1", "T3": "T2"}))
        self.assertEqual([(t["id"], t["after"]) for t in self.state("guide")["tasks"]], [("T1", []), ("T2", ["T1"])])
        self.assertEqual(self.state("guide")["goal"], "guide")
        self.assertEqual([t["status"] for t in self.state("t")["tasks"]], ["open", "cancelled", "cancelled"])
        self.assertEqual(self.ok(run(self.root, "verify", extra=["--all"]))["ok"], True)

    # (m)
    def test_verify_checks_tasks(self):
        self.ok(self.save([{"id": "T1", "text": "a"}]))
        self.assertNotIn("tasks", self.ok(run(self.root, "verify")))                               # 문제 없으면 키 없음
        wd = self.d / "works/t"
        wl = self.wl
        for changes in ({"tasks": [{"id": "T3", "text": "건너뜀"}]}, {"tasks": [{"id": "T1", "after": ["T3"]}, {"id": "T3", "after": ["T1"]}]}):
            events, prev = wl.read_events(wd)
            ev = wl.new_event(events, prev, "RESULT", "codex", "s1", f"손으로 {len(events)}", None, [], changes)
            with open(wd / "events.jsonl", "ab") as f:                                               # save를 거치지 않은 사건(손 편집 가정)
                f.write(json.dumps(ev, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
        r, out = run(self.root, "show")                                                              # fold는 거부하지 않고 보인다
        self.assertEqual(r, 0, out)
        self.assertIn("- T3 [open·막힘(T1)] 건너뜀 [M]", out)
        r, out = run(self.root, "verify")
        res = json.loads(out)
        self.assertEqual((r, res["ok"], res["state_json"]), (1, False, True))
        self.assertEqual(res["tasks"][0], "E0002: tasks T3: 이 작업에 없는 번호입니다. 새 할 일은 다음 번호 T2여야 합니다(현재 최대 T1, 같은 save 안에서는 적힌 순서대로 이어진다).")
        self.assertTrue(res["tasks"][1].startswith("E0003: tasks: after가 순환합니다: T1 → T3 → T1"), res["tasks"])
        self.assertEqual(res["tasks"][2], "할 일 번호가 빠졌습니다: ['T2']")
        self.assertEqual(len(res["tasks"]), 3, res["tasks"])                                         # 끝 그래프의 같은 순환은 다시 적지 않는다
        r, out = run(self.root, "verify", extra=["--all"])
        self.assertEqual((r, json.loads(out)["works"][0]["ok"]), (1, False))
        self.refused(self.save([{"id": "T4", "text": "x"}]), "after가 순환합니다")                    # 순환이 남아 있으면 save도 거부

    def test_hand_edited_malformed_tasks_do_not_crash(self):                                # (m) argon: 손 편집 원장
        self.ok(self.save([{"id": "T1", "text": "a"}, {"id": "T2", "text": "b", "status": "done"}]))
        wd, wl = self.d / "works/t", self.wl
        for changes in ({"tasks": [{"id": "T1", "after": 123}]}, {"tasks": ["T3"]}, {"tasks": {"id": "T3"}},
                        {"tasks": [{"id": "T3", "text": "c", "after": [{"x": 1}], "source": [1]}]}):
            events, prev = wl.read_events(wd)
            ev = wl.new_event(events, prev, "RESULT", "codex", "s1", f"손으로 {len(events)}", None, [], changes)
            with open(wd / "events.jsonl", "ab") as f:
                f.write(json.dumps(ev, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
        def call(cmd, *extra):
            p = subprocess.run([sys.executable, "-B", str(WL), cmd, *extra, "--root", str(self.root)], capture_output=True, text=True,
                               env=dict(clean_env(), WL_TOOL="codex", WL_SESSION_ID="s1"))
            self.assertNotIn("Traceback", p.stderr)
            return p.returncode, p.stdout
        r, out = call("show")
        self.assertEqual(r, 0, out)
        self.assertIn("- T1 [open·시작 가능] a [U]\n- T3 [open·시작 가능] c [M]\n- T2 [done] b [U]\n", out)  # after 123 → [], {"x": 1} 버림
        r, out = call("verify")
        res = json.loads(out)
        self.assertEqual((r, res["ok"], res["state_json"]), (1, False, True))
        self.assertEqual(res["tasks"], ["E0002: tasks T1: after는 할 일 번호(문자열) 목록이어야 합니다. 받은 값: 123",
                                        "E0003: " + wl.TASK_FORM,
                                        'E0004: tasks는 목록이어야 합니다. 받은 값: {"id": "T3"}',
                                        'E0005: tasks T3: after는 할 일 번호(문자열) 목록이어야 합니다. 받은 값: [{"x": 1}]'])
        self.assertEqual(self.state()["tasks"][2]["source"], "model")                                # 문자열 아닌 source → 사건 종류
        self.used(use(self.root, session="c1", tool="claude"), "t")
        for home in (self.home(), self.home(inject_limit={"claude": {"chars": 300}})):                # Hook: 전체·안전망 모두
            r, out = hook(self.root, "hook", session="c1", tool="claude", env=home)
            self.assertEqual(r, 0, out)
            self.assertIn("- T1 [open·시작 가능] a [U]", json.loads(out)["hookSpecificOutput"]["additionalContext"])
        self.ok(new_work(self.root, "b"))
        self.used(use(self.root, "t"), "t")
        out = self.ok(run(self.root, "reassign", extra=["t", "b", "--events", "E0003-E0005", "--quote", "b야"]))  # 손 편집 사건을 옮겨도 실패하지 않는다
        self.assertEqual(out["tasks_moved"], {"T3": "T1"})

    # (n)
    def test_injection_folds_ended_tasks_after_decisions(self):
        self.ok(self.save(decisions=[{"text": f"결정 {i}"} for i in range(1, 26)]))                 # D1~D25: 1단계에서 5건
        self.ok(self.save([{"id": f"T{i}", "text": f"끝난 일 {i} " + "나" * 30, "status": "done" if i % 2 else "cancelled"} for i in range(1, 31)]
                          + [{"id": "T31", "text": "열린 일"}, {"id": "T32", "text": "미룬 일", "status": "deferred"}]))
        (self.root / "a.bin").write_bytes(b"\x00")
        self.ok(self.save(kind="RESULT", artifacts=[{"path": "a.bin"}]))
        def ctx(session, home):
            self.used(use(self.root, session=session, tool="claude"), "t")
            r, out = hook(self.root, "hook", session=session, tool="claude", env=home)
            self.assertEqual(r, 0, out)
            return json.loads(out)["hookSpecificOutput"]["additionalContext"]
        full = ctx("c0", self.home())
        self.assertNotIn("[Worklog 생략]", full)
        self.assertIn("- T1 [done] 끝난 일 1 ", full)
        lim = len(full) - 300                                                                        # 결정 5건(≈80자)으로는 모자라다
        text = ctx("c1", self.home(inject_limit={"claude": {"chars": lim}}))
        line = next(x for x in text.splitlines() if x.startswith("[Worklog 생략]"))
        self.assertEqual(line, f"[Worklog 생략] 주입 상한(claude {lim:,}자)을 넘어 오래된 열린 결정 5건(최근 20건만 남김)·끝난 할 일 30건(done·cancelled) 생략 → show로 확인")
        self.assertIn("## 할 일\n- T31 [open·시작 가능] 열린 일 [U]\n- T32 [deferred] 미룬 일 [U]\n- 끝난 할 일 30건(done·cancelled) 접음 → show\n", text)
        self.assertNotIn("- T1 [done]", text)
        self.assertIn("## 산출물", text)                                                              # 산출물 절보다 먼저 접는다
        text = ctx("c2", self.home(inject_limit={"claude": {"chars": 300}}))
        self.assertIn("·끝난 할 일 30건(done·cancelled)·산출물 절(열린 산출물 1개) 생략 → show로 확인. 생략 후에도 상한 초과", text)
        self.assertIn("- T31 [open·시작 가능] 열린 일 [U]", text)                                      # 열린 할 일은 빼지 않는다
        self.assertIn("- T1 [done] 끝난 일 1 ", self.md())                                            # state.md는 언제나 전부

    # (o)
    def test_rules_block_task_lines(self):
        lines = (WL.parents[1] / "adapters/rules.md").read_text().split("\n")
        self.assertEqual(len(lines), 28)                                                             # 2.34.0: 26(끝 빈 줄 포함) + 2
        i = lines.index(self.TASK_RULE)
        self.assertEqual(lines[i + 1], self.MOVE_RULE)
        self.assertTrue(lines[i - 1].startswith("- 무엇으로 기록할지는 세 질문으로 정한다."))
        self.assertTrue(lines[i + 2].startswith("- `status`는 사용자가 작업이 끝났다고 말하기 전까지"))
        help_ = self.wl.SAVE_HELP
        self.assertIn('  "tasks": [{"id": "T1", "text": "초안 작성", "done_when": "3장까지 씀"}, {"id": "T2", "text": "검토 반영", "after": ["T1"]}],  # 할 일.', help_)
        self.assertIn('"artifacts_gone": [{"path": "draft.md", "reason": "사용자가 지웠다고 확인"}],  # 기록한 산출물을 영구히 지웠을 때(사용자 확인 뒤). '
                      '누락 보고·verify missing에서 빠진다\n  "tasks": [', help_)                       # 기존 줄 그대로, 바로 다음 줄

    # (p)
    def test_old_reader_on_ledger_with_tasks(self):
        old = old_core()
        if not old:
            self.skipTest("git show v2.34.0:core/wl.py 불가")
        self.ok(self.save([{"id": "T1", "text": "a"}, {"id": "T2", "text": "b", "after": ["T1"]}], decisions=[{"text": "3장까지"}]))
        def run_old(cmd):
            p = subprocess.run([sys.executable, "-B", str(old), cmd, "--work", "t", "--root", str(self.root)], capture_output=True, text=True,
                               env=dict(clean_env(), WL_TOOL="codex", WL_SESSION_ID="old"))
            self.assertNotIn("Traceback", p.stderr)
            return p.returncode, p.stdout
        r, out = run_old("verify")                                                                   # 2.34.0 verify: 투영 불일치로 exit 1(거부·오류 아님)
        res = json.loads(out)
        self.assertEqual((r, res["ok"], res["state_json"], res["state_md"], res["events"]), (1, False, False, False, 1))
        self.assertIn(load_wl().VERSION, res["warning_core"])                                      # 2.36.0: 쓴 코어의 번호(고정값 "2.35.0"이던 단언)
        r, out = run_old("show")
        self.assertEqual(r, 0, out)
        self.assertIn("- D1: 3장까지 [U]", out)
        self.assertNotIn("## 할 일", out)
        self.assertNotIn("tasks", self.state())                                                     # 옛 show가 할 일 없이 다시 씀
        r, out = run_old("verify")
        self.assertEqual((r, json.loads(out)["ok"]), (0, True))
        self.assertEqual(len(self.events()), 1)                                                     # 원장은 그대로
        r, out = run(self.root, "show")
        self.assertIn("(현재 상태가 원장과 달라 원장에서 다시 만들었다)", out)
        self.assertIn("- T2 [open·막힘(T1)] b [U]", out)
        self.assertEqual(self.ok(run(self.root, "verify"))["ok"], True)


class Release2380Test(Base):
    """2.38.0 (U39): the closed groups section of SessionStart·use·show is always the two CLOSED_FOLDED lines (state.md,
    state.json, show --json and show --closed unchanged)."""
    LINE = ("## 닫힌 묶음(끝난 하위 작업) — {n}묶음. 목록은 show --closed, 내용은 show --closed <label>\n"
            "- 닫힌 결정도 효력이 있다. 정한 적이 있는지 답하거나 다시 정하기 전에, 묻지 말고 show --closed로 주제 목록을 보고 맞는 묶음을 연다")

    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.d = self.root / ".worklog"
        self.ok(new_work(self.root, "t"))
        self.wl = load_wl()

    def show(self, *extra):
        r, out = run(self.root, "show", tool="claude", extra=["--tool", "claude", "--work", "t", *extra])
        self.assertEqual(r, 0, out)
        return out

    def save(self, payload, session="s1"):
        return self.ok(run(self.root, "save", dict({"type": "REQUEST", "summary": f"s{id(payload)}", "quote": "q"}, **payload), session=session))

    def ctx(self, session):
        use(self.root, session=session, tool="claude")
        r, out = hook(self.root, "hook", session=session, tool="claude")
        self.assertEqual(r, 0, out)
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]

    def test_constant(self):
        self.assertEqual(self.wl.CLOSED_FOLDED, self.LINE)
        self.assertEqual(self.wl.GROUPS_HEAD, "## 닫힌 묶음(끝난 하위 작업) — 전문은 show --closed <label>")   # state.md 머리는 그대로

    def test_two_lines_in_show_use_injection_state_md_unchanged(self):
        self.save({"decisions": [{"text": t} for t in ("a", "b", "c", "d", "e", "f")]})                 # D1~D6
        for ids, label in (("D1-D2", "v1"), ("D3", "v2"), ("D4-D5", "v3")):
            self.ok(run(self.root, "close", {"ids": ids, "label": label, "note": f"{label} 주제 " + "가" * 40}))
        self.save({"decisions": [{"text": "c2", "replaces": "D3"}]})                                    # v2는 0건: 세지 않는다
        md = (self.d / "works/t/state.md").read_text()
        st = json.loads((self.d / "works/t/state.json").read_text())
        groups = [self.wl.group_line(g, st) for g in self.wl.live_groups(st)]
        self.assertEqual(len(groups), 2)
        section = "\n".join([self.wl.GROUPS_HEAD] + groups)
        self.assertIn("\n" + section + "\n", md)                                                         # state.md: 묶음 줄 그대로
        self.assertEqual(md, self.wl.render(st, "t", "t"))
        folded = md.replace(section, self.LINE.format(n=2))
        body = folded.split("\n", 1)[1]                                                                  # 제목 줄(seq·시각·작성자)은 호출마다 같지 않을 수 있다
        line = "\n" + self.LINE.format(n=2) + "\n"
        out = self.show()
        self.assertIn(body, out)                                                                         # show: 묶음 절만 두 줄로 바뀐 state.md
        self.assertNotIn("- v1 (", out)
        r, out = run(self.root, "show")                                                                  # 현재 작업(codex 세션, 기준 16,000B 안)
        self.assertIn(line, out)
        self.assertNotIn("- v3 (", out)
        r, out = use(self.root, session="u1", tool="claude")
        self.assertEqual(r, 0, out)
        self.assertIn(line, out)
        self.assertNotIn("- v1 (", out)
        text = self.ctx("c1")
        self.assertEqual(text.count("## 닫힌 묶음"), 1)
        self.assertIn(line, text)
        self.assertNotIn("v1 주제", text)
        self.assertEqual((self.d / "works/t/state.md").read_text(), md)                                  # show·use·주입 뒤에도 state.md 그대로
        self.assertTrue(self.ok(run(self.root, "verify"))["ok"])
        r, out = run(self.root, "show", extra=["--json"])
        self.assertEqual(json.loads(out)["state"], st)                                                   # show --json의 state = state.json
        r, out = run(self.root, "show", extra=["--closed"])                                              # show --closed는 묶음 줄 그대로
        self.assertTrue(out.startswith("# 닫힌 묶음 — t · t (3개)\n- v1 (D1–D2 중 2건, "), out)
        self.assertIn(" — 남은 항목 없음(state.md·주입에서는 접힘)", out)
        r, out = run(self.root, "show", extra=["--closed", "v3"])
        self.assertIn("- D4: d [U]", out)

    def test_no_section_without_a_live_group(self):
        self.save({"decisions": [{"text": "a"}, {"text": "b"}]})
        for out in (self.show(), self.ctx("c0"),
                    (self.d / "works/t/state.md").read_text()):
            self.assertNotIn("닫힌 묶음", out)
        self.ok(run(self.root, "close", {"ids": "D1", "label": "v1", "note": "n"}))
        self.assertIn("\n" + self.LINE.format(n=1) + "\n", self.show())
        self.ok(run(self.root, "reopen", extra=["--closed", "v1"]))
        for out in (self.show(), self.ctx("c1")):
            self.assertNotIn("닫힌 묶음", out)

    HINT = ("새 결정을 저장했다. 아래 닫힌 묶음의 주제와 겹치면 show --closed <label>로 옛 결정을 확인하고, "
            "새 결정이 옛 결정과 다르면 사용자에게 옛 결정을 알린다(새 결정은 그대로 둔다).")

    def test_closed_topics_only_after_an_added_decision(self):
        """U42: save's closed_topics appears when the event added a decision and a live group exists, latest closed first."""
        self.save({"decisions": [{"text": t} for t in ("a", "b", "c", "d")]})                          # D1~D4
        for ids, label, note in (("D1", "v1", "색: teal"), ("D2", "v2", "가" * 81), ("D3", "v3", "나" * 80)):
            self.ok(run(self.root, "close", {"ids": ids, "label": label, "note": note}))
        out = self.save({"type": "RESULT", "summary": "결과만"})
        self.assertNotIn("closed_topics", out)                                                          # 결정 없음
        out = self.save({"decisions": [{"text": "a"}]})
        self.assertEqual(out["ignored_duplicates"], ["a"])
        self.assertNotIn("closed_topics", out)                                                          # 중복만: 더한 결정 없음
        out = self.save({"decisions": [{"text": "e"}]})
        self.assertEqual(out["closed_topics"], {"hint": self.HINT,
                                                "groups": ["v3: " + "나" * 80, "v2: " + "가" * 79 + "…", "v1: 색: teal"]})
        out = self.save({"decisions": [{"text": "a2", "replaces": "D1"}]})                              # v1은 0건(죽은 묶음)
        self.assertEqual(out["closed_topics"]["groups"], ["v3: " + "나" * 80, "v2: " + "가" * 79 + "…"])
        st = {"closed_groups": [{"label": "old", "note": "", "count": 1}, {"label": "sp", "note": "  ", "count": 1}],
              "artifacts": []}                                                                         # note 없는·공백뿐인 옛 기록
        self.assertEqual(self.wl.closed_topics({"changes": {"decisions": [{"text": "x"}]}}, st)["closed_topics"]["groups"],
                         ["sp", "old"])

    def test_no_closed_topics_without_a_live_group(self):
        out = self.save({"decisions": [{"text": "a"}, {"text": "b"}]})
        self.assertNotIn("closed_topics", out)
        self.ok(run(self.root, "close", {"ids": "D1", "label": "v1", "note": "n"}))
        self.ok(run(self.root, "reopen", extra=["--closed", "v1"]))
        self.assertNotIn("closed_topics", self.save({"decisions": [{"text": "c"}]}))

    def test_closed_topics_at_most_20_groups(self):
        self.save({"decisions": [{"text": f"d{i}"} for i in range(1, 22)]})
        for i in range(1, 21):
            self.ok(run(self.root, "close", {"ids": f"D{i}", "label": f"g{i}", "note": f"n{i}"}))
        topics = self.save({"decisions": [{"text": "new20"}]})["closed_topics"]                     # 정확히 20개: 나머지 안내 없음
        self.assertEqual(topics, {"hint": self.HINT, "groups": [f"g{i}: n{i}" for i in range(20, 0, -1)]})
        self.ok(run(self.root, "close", {"ids": "D21", "label": "g21", "note": "n21"}))
        topics = self.save({"decisions": [{"text": "new"}]})["closed_topics"]
        self.assertEqual(topics["groups"], [f"g{i}: n{i}" for i in range(21, 1, -1)])
        self.assertEqual(topics["hint"], self.HINT + " 그 밖의 묶음 1개는 show --closed.")


class Release2380U41Test(Base):
    """2.38.0 (U41): over ART_MAX open artifacts (one file's spellings counted once) the SessionStart artifacts section shows
    the [기준]·[진행]·[최근] artifacts only, the safety net keeps the [기준] lines, and use·show add the graded lines with their
    reasons under the folder summary. state.md, state.json and the ledger are unchanged."""
    NAMES = [f"docs/n{i}.md" for i in range(18)] + ["docs/PLAN.md", "out/R.md", "lib/R.md", "notes/STATE", "STATE"]

    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.d = self.root / ".worklog"
        self.ok(new_work(self.root, "t"))
        self.wl = load_wl()

    def record(self, paths):
        for p in paths:
            f = self.root / p
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(p)
        sj = self.d / "works/t/state.json"
        st = json.loads(sj.read_text()) if sj.is_file() else {"decisions": [], "constraints": []}
        check = {x["id"]: "미반영: 시험" for x in st["decisions"] + st["constraints"] if not x.get("closed")}
        return self.ok(run(self.root, "save", {"type": "RESULT", "summary": f"r{len(paths)}{paths[-1]}",
                                               "artifacts": [{"path": p} for p in paths], **({"check": check} if check else {})}))

    def build(self):
        """23 files (record order = NAMES); project.md, a Map: decision, waiting, tasks and the next action name some of them."""
        self.record(self.NAMES)
        (self.d / "project.md").write_text("- [P1] 기준 문서는 docs/PLAN.md (worklog:x)\n- [P2] STATE 와 R.md 와 n3 는 일반 낱말\n"
                                           "- [P3] docs/n0.md를 먼저 본다\n")
        self.ok(run(self.root, "save", {
            "type": "D_USER", "summary": "named", "quote": "q",
            "decisions": [{"text": "Map: 흐름은 n1.md에 있다"}, {"text": "docs/n2.md 형식 유지"}],
            "waiting": ["확인 필요: docs/n0.md 재검토", "out/R.md 확인"],
            "tasks": [{"id": "T1", "text": "docs/n4.md 고치기"}, {"id": "T2", "text": "docs/n5.md 끝", "status": "done"},
                      {"id": "T3", "text": "반영", "done_when": "n6.md 반영", "status": "deferred"}],
            "next_action": "docs/n7.mdx 와 x/docs/n8.md 와 n9.md.bak 정리"}))
        return json.loads((self.d / "works/t/state.json").read_text())

    def grades(self, st):
        return self.wl.artifact_grades(st, self.root, (self.d / "project.md").read_text() if (self.d / "project.md").is_file() else "")

    def ctx(self, session, env=None):
        use(self.root, session=session, tool="claude")
        r, out = hook(self.root, "hook", session=session, tool="claude", env=env)
        self.assertEqual(r, 0, out)
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]

    def section(self, text):
        """"\n## 산출물…" up to the next blank line or heading."""
        head, *rest = text[text.index("\n## 산출물") + 1:].split("\n")
        lines = [head]
        for x in rest:
            if not x or x.startswith("## "):
                break
            lines.append(x)
        return "\n" + "\n".join(lines)

    def test_grades_names_and_one_grade_per_file(self):
        g = self.grades(self.build())
        rows = [(r["grade"], r["path"], r["why"]) for r in g["rows"]]
        recent = [f"docs/n{i}.md" for i in range(11, 18)] + ["lib/R.md", "notes/STATE", "STATE"]
        self.assertEqual(rows, [("기준", "docs/n0.md", ["P3"]),             # 대기에도 있지만 위 등급 하나만, 이유도 기준 쪽만
                                ("기준", "docs/n1.md", ["D1"]),             # Map: 결정의 파일 이름(그 이름은 하나뿐)
                                ("기준", "docs/PLAN.md", ["P1"]),
                                ("진행", "docs/n4.md", ["T1"]),             # 열린 할 일
                                ("진행", "docs/n6.md", ["T3"]),             # deferred 할 일의 done_when
                                ("진행", "out/R.md", ["대기"])]             # R.md는 둘이라 경로 전체로만 일치
                         + [("최근", p, []) for p in recent])
        self.assertEqual((g["n"], g["count"]), (23, {"기준": 3, "진행": 3, "최근": 10}))
        named = {p for _, p, _ in rows}
        for p in ("docs/n2.md", "docs/n3.md", "docs/n5.md", "docs/n7.md", "docs/n8.md", "docs/n9.md"):
            self.assertNotIn(p, named)  # Map 아닌 결정 · 확장자 없는 n3 · 끝난 할 일 · n7.mdx · x/docs/n8.md · n9.md.bak
        self.assertEqual(len(named), len(rows))                                                          # 한 파일은 한 줄

    def test_name_rules(self):
        self.record([f"a/f{i}.md" for i in range(14)] + ["out/R.md", "lib/R.md", "notes/STATE", "STATE"])
        st = json.loads((self.d / "works/t/state.json").read_text())
        g = lambda text: [(r["grade"], r["path"]) for r in self.grades(dict(st, next_action=text))["rows"] if r["grade"] != "최근"]
        self.assertEqual(g("R.md 를 본다"), [])                                                             # 이름이 겹치면 이름만으로는 일치하지 않음
        self.assertEqual(g("lib/R.md 를 본다"), [("진행", "lib/R.md")])
        self.assertEqual(g(f"{self.root}/out/R.md 를 본다"), [("진행", "out/R.md")])                          # 절대 표기도 같은 파일
        self.assertEqual(g("STATE 와 INDEX 를 본다"), [])                                                   # 확장자 없는 이름(루트의 STATE도)
        self.assertEqual(g("notes/STATE 를 본다"), [("진행", "notes/STATE")])                                # 경로 전체는 일치
        self.assertEqual(g("f3.md를 본다. f4.md."), [("진행", "a/f3.md"), ("진행", "a/f4.md")])               # 한글 조사·마침표 뒤
        self.assertEqual(g("f3.mdx 와 b/a/f4.md 와 f5.md.bak 과 F6.md"), [])

    def test_same_file_counts_once_and_fifteen_unchanged(self):
        self.record([f"docs/m{i}.md" for i in range(14)] + ["docs/a.md"])
        self.record(["./docs/a.md"])
        self.record([str(self.root / "docs/a.md")])                                                    # 기록 17건 = 파일 15개
        st = json.loads((self.d / "works/t/state.json").read_text())
        self.assertEqual(len(st["artifacts"]), 17)
        self.assertIsNone(self.grades(st))
        md = (self.d / "works/t/state.md").read_text()
        self.assertEqual(self.section(self.ctx("c0")), self.section(md))                               # 15개 이하: 주입은 지금 그대로
        self.assertEqual(self.section(run(self.root, "show")[1]), self.section(md))                    # show도
        self.record(["docs/m14.md"])                                                                   # 파일 16개
        g = self.grades(json.loads((self.d / "works/t/state.json").read_text()))
        self.assertEqual(g["n"], 16)
        self.assertEqual([r["path"] for r in g["rows"] if r["path"].endswith("/a.md")], [str(self.root / "docs/a.md")])  # 한 줄, 가장 최근 표기
        sect = self.section(self.ctx("c1"))
        self.assertTrue(sect.startswith("\n## 산출물 — 열린 16개 중 10개 표시(기준 0 · 진행 0 · 최근 10), 나머지는 show\n- [최근] "), sect)
        self.assertEqual(sect.count("a.md"), 1)
        self.assertNotIn("폴더별 요약", sect)

    def test_injection_section_and_closed_line(self):
        self.build()
        self.record(["old/x.md"])
        self.ok(run(self.root, "close", {"label": "v1", "note": "옛 것", "artifacts": ["old/x.md"]}))
        st = json.loads((self.d / "works/t/state.json").read_text())
        rows = self.grades(st)["rows"]
        sect = self.section(self.ctx("c1")).split("\n")[1:]
        self.assertEqual(sect[0], "## 산출물 — 열린 23개 중 16개 표시(기준 3 · 진행 3 · 최근 10), 나머지는 show")
        self.assertEqual(sect[1:-1], [f"- [{r['grade']}] {r['path']} sha256:{r['art']['sha256'][:12]} ({r['art']['event']})" for r in rows])
        self.assertEqual(sect[-1], "- 닫힘: 폴더 1개·산출물 1개 → show --closed")                            # 닫힌 산출물 줄은 그대로

    def test_safety_net_keeps_base_lines(self):
        self.build()
        tight = Path(tempfile.mkdtemp())
        (tight / "config.json").write_text(json.dumps({"update": "off", "inject_limit": {"claude": {"chars": 500}}}))
        text = self.ctx("c1", env={"WL_HOME": str(tight)})
        self.assertIn("\n## 산출물 — 열린 23개 중 기준 3개만 표시, 나머지는 show\n", text)                    # 절이 없으면 오류가 아니라 실패로
        sect = self.section(text).split("\n")[1:]
        self.assertEqual(sect, ["## 산출물 — 열린 23개 중 기준 3개만 표시, 나머지는 show",
                                "- [기준] docs/n0.md sha256:" + self.sha("docs/n0.md") + " (E0001)",
                                "- [기준] docs/n1.md sha256:" + self.sha("docs/n1.md") + " (E0001)",
                                "- [기준] docs/PLAN.md sha256:" + self.sha("docs/PLAN.md") + " (E0001)"])
        self.assertIn("·산출물 절(열린 산출물 23개 중 기준 3개만 남김) 생략 → show로 확인", text)
        (self.d / "project.md").unlink()                                                               # 기준이 0개(Map: 결정은 남음)
        self.ok(run(self.root, "save", {"type": "D_USER", "summary": "nomap", "quote": "q", "decisions": [{"text": "흐름 문서 없음", "replaces": "D1"}]}))
        text = self.ctx("c2", env={"WL_HOME": str(tight)})
        self.assertNotIn("## 산출물", text)                                                              # 절 전체를 뺀다(지금처럼)
        self.assertIn("·산출물 절(열린 산출물 23개) 생략 → show로 확인", text)

    def sha(self, p):
        return hashlib.sha256((self.root / p).read_bytes()).hexdigest()[:12]

    def test_show_reasons_fold_and_state_md_unchanged(self):
        st = self.build()
        md, sj = (self.d / "works/t/state.md").read_text(), (self.d / "works/t/state.json").read_bytes()
        self.assertEqual(md, self.wl.render(st, "t", "t"))
        self.assertNotIn("[기준]", md)
        r, out = run(self.root, "show", tool="claude", extra=["--tool", "claude", "--work", "t"])
        sect = self.section(out).split("\n")[1:]
        self.assertEqual(sect[0], "## 산출물 — 23개, 폴더별 요약(전체 목록·해시는 state.json)")                  # 머리·폴더 줄은 그대로
        self.assertEqual(sect[:6], self.section(md).split("\n")[1:])
        self.assertEqual(sect[6:12], ["- [기준] docs/n0.md ← P3", "- [기준] docs/n1.md ← D1", "- [기준] docs/PLAN.md ← P1",
                                      "- [진행] docs/n4.md ← T1", "- [진행] docs/n6.md ← T3", "- [진행] out/R.md ← 대기"])
        self.assertEqual(sect[12:], [f"- [최근] {p}" for p in [f"docs/n{i}.md" for i in range(11, 18)] + ["lib/R.md", "notes/STATE", "STATE"]])
        r, used = use(self.root, session="u1", tool="claude")
        self.assertIn("\n- [기준] docs/PLAN.md ← P1\n", used)
        # 2.37.0 U36: 출력 기준을 넘으면 등급 줄도 산출물 절과 함께 접히고, show --folded가 그 줄을 보인다
        evs = [json.loads(x) for x in (self.d / "works/t/events.jsonl").read_text().splitlines()]
        g = self.grades(st)
        full = self.wl.show_state(st, self.wl.close_hint(evs, st), "t", "t", "codex", None, g)[0]
        home = Path(tempfile.mkdtemp())
        (home / "config.json").write_text(json.dumps({"update": "off", "show_limit": {"codex": {"bytes": len(full.encode()) - 1}}}))
        r, out = run(self.root, "show", extra=["--tool", "codex", "--work", "t"], env={"WL_HOME": str(home)})
        n = len(self.wl.artifact_section(st, g)[1])
        self.assertIn(f"\n## 산출물 — 열린 23개\n- 접음: 목록 {n}줄 → show --folded --work t --tool codex\n", out)
        self.assertNotIn("[기준]", out)
        r, out = run(self.root, "show", extra=["--folded", "--tool", "codex", "--work", "t"], env={"WL_HOME": str(home)})
        self.assertIn("\n- [기준] docs/PLAN.md ← P1\n", out)
        self.assertIn("\n- [최근] STATE\n", out)
        self.assertEqual((self.d / "works/t/state.md").read_text(), md)                                  # show·use·주입 뒤에도 그대로
        self.assertEqual((self.d / "works/t/state.json").read_bytes(), sj)
        self.assertTrue(self.ok(run(self.root, "verify"))["ok"])

    def test_folder_and_name_matches_the_end_of_the_real_path(self):
        far = Path(tempfile.mkdtemp()).resolve() / "ctl"                                              # 작업 루트 밖(실제 원장의 ../../worklog-control/… 꼴)
        for p in ("shared/STATE.md", "shared/DECISIONS.md"):
            (far / p).parent.mkdir(parents=True, exist_ok=True)
            (far / p).write_text(p)
        self.record([f"a/f{i}.md" for i in range(12)] + ["docs/STATE.md", "x1/shared/R.md", "x2/shared/R.md", "deep/notes/STATE"])
        self.record([str(far / "shared/STATE.md")])
        self.record([os.path.relpath(far / "shared/DECISIONS.md", self.root)])                         # ../…/ctl/shared/DECISIONS.md
        st = json.loads((self.d / "works/t/state.json").read_text())
        g = lambda text: [(r["grade"], r["path"]) for r in self.grades(dict(st, next_action=text))["rows"] if r["grade"] != "최근"]
        self.assertEqual(g("STATE.md 를 본다"), [])                                                       # 이름만: STATE.md가 둘이라 불일치(그대로)
        self.assertEqual(g("shared/STATE.md·DECISIONS.md 를 본다"),                                        # 폴더/이름이 실제 경로 끝과 일치, 이름만도 하나뿐
                         [("진행", str(far / "shared/STATE.md")), ("진행", os.path.relpath(far / "shared/DECISIONS.md", self.root))])
        self.assertEqual(g("ctl/shared/STATE.md 를 본다"), [("진행", str(far / "shared/STATE.md"))])        # 더 긴 끝부분
        self.assertEqual(g("x/shared/STATE.md 와 y/docs/STATE.md 를 본다"), [])                            # 앞 구성 요소가 다르다
        self.assertEqual(g("./docs/STATE.md 를 본다"), [("진행", "docs/STATE.md")])                         # ./를 떼고 같은 규칙
        self.assertEqual(g("../docs/STATE.md 를 본다"), [])
        self.assertEqual(g("shared/R.md 를 본다"), [])                                                    # 끝부분이 겹치는 파일이 둘: 불일치
        self.assertEqual(g("x2/shared/R.md 를 본다"), [("진행", "x2/shared/R.md")])
        self.assertEqual(g("notes/STATE 를 본다"), [])                                                    # 확장자 없는 마지막 요소는 대조하지 않음
        (self.d / "project.md").write_text("- [P2] 기준: shared/STATE.md·DECISIONS.md·INDEX.md\n")
        rows = self.grades(st)["rows"]
        self.assertEqual([(r["grade"], r["why"]) for r in rows if r["path"] == str(far / "shared/STATE.md")], [("기준", ["P2"])])

    def test_recent_by_event_number(self):
        self.record([f"a/f{i}.md" for i in range(20)])                                                 # E0001, 목록 위치 0~19
        (self.root / "moved").mkdir()
        (self.root / "moved/g0.md").write_text("g0")
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "mv", "artifacts_moved": {"a/f0.md": "moved/g0.md"}}))  # E0002, 위치는 0 그대로
        st = json.loads((self.d / "works/t/state.json").read_text())
        self.assertEqual(st["artifacts"][0]["path"], "moved/g0.md")
        recent = [r["path"] for r in self.grades(st)["rows"] if r["grade"] == "최근"]
        self.assertEqual(recent, [f"a/f{i}.md" for i in range(11, 20)] + ["moved/g0.md"])           # 사건 번호 순, 같은 사건이면 목록 뒤가 최근
        self.record(["a/f5.md"])                                                                       # 다시 기록(E0003): 가장 최근
        st = json.loads((self.d / "works/t/state.json").read_text())
        recent = [r["path"] for r in self.grades(st)["rows"] if r["grade"] == "최근"]
        self.assertEqual(recent, [f"a/f{i}.md" for i in range(12, 20)] + ["moved/g0.md", "a/f5.md"])

    def test_name_boundaries_letters_before_plus_after(self):
        self.record([f"a/f{i}.md" for i in range(14)] + ["docs/a.md", "docs/한글a.md", "docs/a.md+backup", "docs/보고서.md"])
        st = json.loads((self.d / "works/t/state.json").read_text())
        g = lambda text: [r["path"] for r in self.grades(dict(st, next_action=text))["rows"] if r["grade"] != "최근"]
        self.assertEqual(g("한글a.md 를 본다"), ["docs/한글a.md"])                                           # 앞에 한글이 붙은 a.md는 a.md가 아님
        self.assertEqual(g("a.md+backup 를 본다"), ["docs/a.md+backup"])                                    # 뒤에 +가 이어진 a.md도
        self.assertEqual(g("+a.md 를 본다"), [])                                                          # 앞에 +가 붙은 a.md도(뒤쪽과 대칭)
        self.assertEqual(g("docs/a.md+backup 와 docs/한글a.md"), ["docs/한글a.md", "docs/a.md+backup"])       # ①③도 같은 경계
        self.assertEqual(g("a.md를 본다"), ["docs/a.md"])                                                   # 뒤의 한글 조사는 허용
        self.assertEqual(g("한글a.md를 본다"), ["docs/한글a.md"])                                            # 한글 이름 파일 자체 + 조사
        self.assertEqual(g("새보고서.md 와 보고서.md를"), ["docs/보고서.md"])
        self.assertEqual(g("새보고서.md 만"), [])

    def test_closed_replaced_and_ended_do_not_grade(self):
        self.record([f"a/f{i}.md" for i in range(20)])                                                 # f0~f3은 최근 10개 밖
        self.ok(run(self.root, "save", {"type": "D_USER", "summary": "maps", "quote": "q", "decisions": [
            {"text": "Map: 흐름은 f0.md"}, {"text": "Map: 표는 f1.md"}],
            "tasks": [{"id": "T1", "text": "f2.md 고치기", "status": "done"}, {"id": "T2", "text": "f3.md 고치기", "status": "cancelled"}]}))
        self.ok(run(self.root, "close", {"ids": "D1", "label": "v1", "note": "흐름"}))                   # 닫힌 Map 결정
        self.ok(run(self.root, "save", {"type": "D_USER", "summary": "repl", "quote": "q", "decisions": [{"text": "Map: 표는 없음", "replaces": "D2"}]}))  # 대체된 결정
        st = json.loads((self.d / "works/t/state.json").read_text())
        self.assertTrue(any(x["id"] == "D1" and x.get("closed") for x in st["decisions"]))
        self.assertNotIn("D2", [x["id"] for x in st["decisions"]])
        g = self.grades(st)
        self.assertEqual(g["count"], {"기준": 0, "진행": 0, "최근": 10})
        self.assertFalse({f"a/f{i}.md" for i in range(4)} & {r["path"] for r in g["rows"]})           # 등급도 줄도 없음

    def test_root_extensionless_bare_word_only(self):
        self.record([f"a/f{i}.md" for i in range(15)] + ["STATE"])                                    # 루트의 확장자 없는 파일, 열린 16개
        g = lambda text: [r["path"] for r in self.grades(dict(json.loads((self.d / "works/t/state.json").read_text()),
                                                              next_action=text))["rows"] if r["grade"] != "최근"]
        self.assertEqual(g("STATE 를 본다"), [])                                                          # 폴더 없는 낱말 STATE: ①에서도 빼는 표기
        self.assertEqual(g(f"{self.root}/STATE 를 본다"), ["STATE"])                                       # 같은 파일의 절대 경로: ①로 일치
        self.assertEqual(g("./STATE 를 본다"), [])                                                        # 기록되지 않은 ./STATE는 아직 아님
        self.record(["./STATE"])                                                                       # 같은 파일을 ./STATE로 다시 기록
        self.assertEqual(g("./STATE 를 본다"), ["./STATE"])                                                # 기록된 ./STATE: ①로 일치(표시는 최근 표기)
        self.assertEqual(g("STATE 를 본다"), [])


class Release2390Test(Base):
    """2.39.0 (U44): the save result carries what the save changed and the counts (decisions·waiting keys gone, counts and warnings
    before work, seq and verified); the SessionStart injection gets a size line at 90% of its limit or more."""
    FRONT = ["ok", "saved", "open_decisions", "waiting_count", "waiting_dropped_n", "off",
             "notice", "warning", "warning_core", "warning_install", "warning_worktree"]
    BACK = ["work", "seq", "verified", "closed_topics", "waiting_dropped", "waiting_added", "decisions_changed", "constraints", "next_action",
            "artifacts_missing", "unreflected", "self_quoted", "ignored_duplicates", "closed_groups", "hooks"]

    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.d = self.root / ".worklog"
        self.ok(new_work(self.root, "t"))
        self.wl = load_wl()
        self.n = 0

    def save(self, payload, session="s1", extra=()):
        self.n += 1
        return self.ok(run(self.root, "save", dict({"type": "REQUEST", "summary": f"s{self.n}", "quote": "q"}, **payload),
                           session=session, extra=extra))

    def state(self):
        return json.loads((self.d / "works/t/state.json").read_text())

    def home(self, **config):
        h = Path(tempfile.mkdtemp())
        (h / "config.json").write_text(json.dumps(dict({"update": "off"}, **config)))
        return {"WL_HOME": str(h)}

    def assert_order(self, out):
        self.assertEqual(list(out), [k for k in self.FRONT + self.BACK if k in out])

    # --- save 결과 ---
    def test_save_decisions_changed_and_counts(self):                                              # (a)
        out = self.save({"decisions": [{"text": "a"}, {"text": "b", "source": "model"}]})
        self.assertEqual(out["decisions_changed"], ["D1: a [U]", "D2: b [M]"])
        self.assertEqual((out["open_decisions"], out["waiting_count"]), (2, 0))
        out = self.save({"type": "RESULT", "summary": "결과만"})
        self.assertNotIn("decisions_changed", out)                                                   # 결정 없음: 키 없음
        self.assertEqual(out["open_decisions"], 2)
        out = self.save({"type": "D_AGENT", "summary": "m", "decisions": [{"text": "c"}]})
        self.assertEqual(out["decisions_changed"], ["D3: c [M]"])
        self.assertEqual(out["open_decisions"], 3)
        self.assert_order(out)

    def test_save_replace_open_and_closed(self):                                                   # (b)
        self.save({"decisions": [{"text": t} for t in ("a", "b", "c")]})
        out = self.save({"decisions": [{"text": "a2", "replaces": "D1"}]})                        # 열린 결정 대체: 수 그대로
        self.assertEqual(out["decisions_changed"], ["D4: a2 (대체: D1) [U]"])
        self.assertEqual(out["open_decisions"], 3)
        self.ok(run(self.root, "close", {"ids": "D2", "label": "v1", "note": "n"}))
        out = self.save({"type": "CHECKPOINT", "summary": "닫은 뒤"})
        self.assertEqual(out["open_decisions"], 2)                                                   # 닫힌 D2는 세지 않는다
        out = self.save({"decisions": [{"text": "b2", "replaces": "D2"}]})                        # 닫힌 결정 대체: 수가 는다
        self.assertEqual(out["decisions_changed"], ["D5: b2 (대체: D2) [U]"])
        self.assertEqual(out["open_decisions"], 3)

    def test_save_duplicates_not_in_decisions_changed(self):                                       # (c)
        self.save({"decisions": [{"text": "a"}]})
        out = self.save({"decisions": [{"text": "a"}, {"text": "new"}]})
        self.assertEqual(out["decisions_changed"], ["D2: new [U]"])
        self.assertEqual(out["ignored_duplicates"], ["a"])
        out = self.save({"decisions": [{"text": "a"}]})
        self.assertNotIn("decisions_changed", out)
        self.assertEqual(out["ignored_duplicates"], ["a"])
        self.assertEqual(out["open_decisions"], 2)

    def test_save_waiting_changes(self):                                                           # (d)
        A, A2, B = "확인 필요: A", "확인 필요: A(고침)", "B 대기"
        out = self.save({"waiting": [A, A, B]})
        self.assertEqual((out["waiting_added"], out["waiting_count"]), ([A, A, B], 3))
        self.assertFalse({"waiting_dropped", "waiting_dropped_n"} & set(out))
        for payload in ({}, {"waiting": [A, A, B]}):                                                 # 입력 생략·같은 목록: 증감 없음
            out = self.save(payload)
            self.assertFalse({"waiting_added", "waiting_dropped", "waiting_dropped_n"} & set(out), out)
            self.assertEqual(out["waiting_count"], 3)
        out = self.save({"waiting": [A, B]})                                                         # 반복 항목: A 한 건 빠짐
        self.assertEqual((out["waiting_dropped"], out["waiting_dropped_n"], out["waiting_count"]), ([A], 1, 2))
        self.assertNotIn("waiting_added", out)
        self.assert_order(out)
        out = self.save({"waiting": [B, A]})                                                         # 재정렬: 증감 없음
        self.assertFalse({"waiting_added", "waiting_dropped", "waiting_dropped_n"} & set(out), out)
        out = self.save({"waiting": [B, A2]})                                                        # 문구 수정: 옛 빠짐 + 새 더함
        self.assertEqual((out["waiting_dropped"], out["waiting_added"], out["waiting_dropped_n"]), ([A], [A2], 1))
        out = self.save({"waiting": []})                                                             # 빈 목록: 옛 순서로 모두 빠짐
        self.assertEqual((out["waiting_dropped"], out["waiting_dropped_n"], out["waiting_count"]), ([B, A2], 2, 0))
        self.assertNotIn("waiting_added", out)
        self.assertEqual(self.wl.multiset_diff(["x", "y", "x", "z"], ["z", "x", "w"]), (["y", "x"], ["w"]))

    def test_save_ts_past_waiting_unchanged(self):                                                 # (e)
        self.save({"waiting": ["지금 대기"]})
        out = self.save({"type": "CHECKPOINT", "summary": "옛 사건", "waiting": ["옛 대기"]}, extra=["--ts", "2020-01-01T00:00:00Z"])
        self.assertFalse({"waiting_added", "waiting_dropped", "waiting_dropped_n"} & set(out), out)   # 지금의 대기는 그대로
        self.assertEqual(out["waiting_count"], 1)
        self.assertEqual(self.state()["waiting"], ["지금 대기"])

    def test_save_old_keys_gone(self):                                                             # (f)
        out = self.save({"decisions": [{"text": "a"}], "constraints": ["게시 금지"], "waiting": ["w"], "next_action": "n"})
        self.assertNotIn("decisions", out)
        self.assertNotIn("waiting", out)
        self.assertEqual((out["constraints"], out["next_action"]), (["C1: 게시 금지 [U]"], "n"))   # 제약·다음 행동은 그대로

    def test_hook_warning_size(self):
        self.assertEqual(len(self.wl.HOOK_WARNING.encode("utf-8")), 237)

    def test_save_warning_prefix(self):
        before = self.wl.empty_state()
        after = self.wl.empty_state()
        before["waiting"] = ["old"] * 999
        after["waiting"] = ["new"] * 999
        after["decisions"] = [{}] * 9999
        ev = {"id": "E99999", "seq": 99999, "changes": {"waiting": after["waiting"]}}
        (self.d / "off").touch()
        ends = []
        for wid in ("t", "w" * 40):
            out = self.wl.save_result(self.d, "codex", "fresh", wid, ev, [], before, after, [], [], [], [])
            self.assertEqual((out["work"], out["waiting_dropped_n"], out["off"]), (wid, 999, True))
            self.assertEqual(out["warning"], self.wl.HOOK_WARNING)
            self.assert_order(out)
            raw = json.dumps(out, ensure_ascii=False).encode("utf-8")
            field = ('"warning": ' + json.dumps(out["warning"], ensure_ascii=False)).encode("utf-8")
            ends.append(raw.index(field) + len(field))
            self.assertLessEqual(ends[-1], 398)
        self.assertEqual(ends[0], ends[1])

    def test_save_key_order_with_warnings(self):                                                   # (g)
        (self.d / "install.json").write_text(json.dumps({"codex": {"version": "2.1.0", "rules_src_sha": "0" * 64, "installed_at": "x"}}))
        self.save({"decisions": [{"text": "a"}, {"text": "b"}], "waiting": ["w1", "w2"]})
        self.ok(run(self.root, "close", {"ids": "D1", "label": "v1", "note": "첫 묶음"}))
        (self.root / "a.bin").write_bytes(b"\x00")
        self.save({"type": "RESULT", "summary": "art", "artifacts": [{"path": "a.bin"}]})
        (self.root / "a.bin").unlink()
        (self.root / ".git").write_text("gitdir: /elsewhere\n")                                    # worktree 경고
        out = self.save({"decisions": [{"text": "c"}], "waiting": ["w2", "w3"]})
        for k in ("notice", "warning_install", "warning_worktree", "closed_topics", "waiting_dropped", "waiting_added", "decisions_changed",
                  "artifacts_missing", "closed_groups", "waiting_dropped_n"):
            self.assertIn(k, out)
        self.assert_order(out)
        self.assertEqual(list(out)[:7], self.FRONT[:5] + ["notice", "warning_install"])
        start = list(out).index("warning_worktree")
        self.assertEqual(list(out)[start:start + 5], ["warning_worktree", "work", "seq", "verified", "closed_topics"])
        self.assertEqual(list(out)[-1], "hooks")
        use(self.root, session="s2")                                                                 # Hook 기록이 없는 세션: warning
        out = self.save({"type": "CHECKPOINT", "summary": "s2"}, session="s2")
        self.assertIn("warning", out)
        self.assert_order(out)
        events = (self.d / "works/t/events.jsonl").read_text().splitlines()
        last = json.loads(events[-1])
        last["core"] = "2.99.0"                                                                      # 새 부 번호 코어가 쓴 사건: warning_core
        (self.d / "works/t/events.jsonl").write_text("\n".join(events[:-1] + [json.dumps(last, ensure_ascii=False, separators=(",", ":"))]) + "\n")
        out = self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "s3"}, session="s2"))
        self.assertIn("warning_core", out)
        self.assert_order(out)
        self.assertLess(list(out).index("warning_core"), list(out).index("constraints"))
        self.ok(run(self.root, "off", extra=["--quote", "꺼"]))
        out = self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "꺼진 뒤"}, session="s2"))
        self.assertTrue(out["off"])
        self.assert_order(out)
        self.assertLess(list(out).index("off"), list(out).index("warning_core"))

    # --- 주입 크기 안내 ---
    def ctx(self, tool="claude", env=None, root=None):
        self.n += 1
        session = f"h{self.n}"
        if root is None:
            use(self.root, session=session, tool=tool)
        r, out = hook(root or self.root, "hook", session=session, tool=tool, env=env)
        self.assertEqual(r, 0, out)
        out = json.loads(out)
        return out["injectSteps"][0]["systemMessage"]["systemMessage"] if tool == "agy" else out["hookSpecificOutput"]["additionalContext"]

    def base(self, tool="claude"):
        return self.ctx(tool, self.home(inject_limit="off"))

    def lim(self, tool="claude", **unit):
        return self.home(inject_limit={tool: dict({"chars": None, "bytes": None}, **unit)})

    def pad(self, n, ch="x", decisions=5):
        self.save({"decisions": [{"text": f"결정 {i} " + "가" * 20} for i in range(decisions)], "waiting": [ch * n]})

    NEAR = "상한에 가깝다: 사용자에게 결정 닫기·대기 정리를 제안한다"

    def size_line(self, text):
        lines = [x for x in text.split("\n") if self.NEAR in x]
        self.assertEqual(len(lines), 1, text)
        return lines[0]

    def assert_numbers(self, text, line, lim):                                                     # (p) 적힌 숫자 = 최종 글의 크기
        got = dict((u, (int(a.replace(",", "")), int(b.replace(",", "")))) for a, b, u in re.findall(r"([\d,]+)/([\d,]+)(자|B)", line))
        want = {"자": len(text), "B": len(text.encode())}
        self.assertTrue(got, line)
        self.assertEqual(set(got), set(lim), line)                                                   # 적힌 단위 = 기대한 단위
        for u, (a, b) in got.items():
            self.assertEqual((a, b), (want[u], lim[u]), line)

    def test_inject_threshold_below_exact_above(self):                                             # (i) (p)
        n = 1000
        self.pad(n)
        for _ in range(12):
            full = self.base()
            if len(full) % 9 == 0:
                break
            n += 9 - len(full) % 9
            self.save({"type": "CHECKPOINT", "summary": f"pad{self.n}", "waiting": ["x" * n]})
        self.assertEqual(len(full) % 9, 0)
        exact = len(full) * 10 // 9
        below = self.ctx(env=self.lim(chars=exact + 1))                                              # 문턱 바로 아래: 안내 없음, 같은 글
        self.assertEqual(below, full)
        self.assertNotIn(self.NEAR, below)
        at = self.ctx(env=self.lim(chars=exact))                                                     # 정확히 90%: 안내
        line = self.size_line(at)
        self.assertTrue(line.startswith("[Worklog 크기] 주입 "), line)
        self.assertEqual(line, f"[Worklog 크기] 주입 {len(at):,}/{exact:,}자. {self.NEAR}")
        self.assertEqual(at.split("\n")[2], line)                                                   # 머리 두 줄 다음 자리
        self.assertEqual(at.replace(line + "\n", "", 1), full)                                      # 안내 줄만 더해졌다
        self.assert_numbers(at, line, {"자": exact})
        above = self.ctx(env=self.lim(chars=len(full) + 100))                                        # 위(95% 안팎): 안내
        self.assert_numbers(above, self.size_line(above), {"자": len(full) + 100})
        self.assertNotIn("[Worklog 생략]", above)

    def test_inject_below_threshold_same_as_2380_core(self):                                       # (i) 2.38.0 코어(master 07c1b45)와 글자 비교
        old = old_core("07c1b45")
        if not old:
            self.skipTest("git show 07c1b45:core/wl.py 불가(2.38.0 코어 커밋이 없는 클론)")
        self.pad(1000)
        full = self.base()
        lim = len(full) * 10 // 9 + 1                                                                # 문턱 바로 아래
        below = self.ctx(env=self.lim(chars=lim))
        self.assertEqual(below, full)
        self.n += 1
        session = f"h{self.n}"
        use(self.root, session=session, tool="claude")
        p = subprocess.run([sys.executable, "-B", str(old), "hook", "--tool", "claude"], input=json.dumps({"cwd": str(self.root), "session_id": session}),
                           capture_output=True, text=True, env=dict(clean_env(), **self.lim(chars=lim)), cwd=tempfile.gettempdir())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"], below)

    def test_inject_folded_codex_bytes_full_line(self):                                            # 보충: Codex 바이트 단위 접힌 생략 줄 전체
        self.folded_state(wait="x" * 3000)                                                           # 접은 뒤에도 90% 이상이 되게
        full = self.base("codex")
        lim = len(full.encode()) - 100
        text = self.ctx("codex", self.lim("codex", bytes=lim))
        lines = [x for x in text.split("\n") if x.startswith("[Worklog 생략]")]
        self.assertEqual(len(lines), 1, text)
        size = len(text.encode())
        self.assertEqual(lines[0], f"[Worklog 생략] 주입 상한(codex {lim:,}B)을 넘어 오래된 열린 결정 6건(최근 20건만 남김) 생략 → show로 확인"
                                   f" (접은 뒤 {size:,}/{lim:,}B. {self.NEAR})")
        self.assertLessEqual(size, lim)
        self.assert_numbers(text, lines[0], {"B": lim})
        self.assertEqual(text.split("\n")[2], self.wl.CODEX_SHOW_LINE)

    def test_save_result_keeps_unknown_report_keys(self):                                          # 보충: 경고 함수에 새 키가 생겨도 빠지지 않는다
        tmp = Path(tempfile.mkdtemp())
        st = self.wl.empty_state()
        ev = {"id": "E0001", "seq": 1, "changes": {}}
        args = (tmp, "codex", "s", "t", ev, [], st, st, [], [], [], [])
        base = {"hooks": {"stop": True}, "warning": "w", "warning_worktree": "x"}
        with mock.patch.object(self.wl, "hooks_report", return_value=base), mock.patch.object(self.wl, "core_report", return_value={}):
            plain = self.wl.save_result(*args)
        with mock.patch.object(self.wl, "hooks_report", return_value=dict(base, zeta=1, alpha=2)), \
                mock.patch.object(self.wl, "core_report", return_value={"core_new": 3}):
            out = self.wl.save_result(*args)
        self.assertEqual(list(out)[-4:], ["core_new", "zeta", "alpha", "hooks"])                     # hooks 바로 앞, 원래 순서
        self.assertEqual((out["core_new"], out["zeta"], out["alpha"]), (3, 1, 2))
        self.assertEqual({k: v for k, v in out.items() if k not in ("core_new", "zeta", "alpha")}, plain)  # 나머지 키·값 그대로
        self.assertEqual([k for k in out if k in plain], list(plain))                               # 나머지 순서 그대로

    def folded_state(self, wait="w"):
        self.save({"decisions": [{"text": f"결정 {i} " + "가" * 30} for i in range(26)], "waiting": [wait]})  # 26 > KEEP_OPEN 20

    def test_inject_folded_one_line_and_unfolded_line(self):                                       # (j) (p)
        self.folded_state()
        full = self.base()
        lim = len(full) - 100
        text = self.ctx(env=self.lim(chars=lim))
        lines = [x for x in text.split("\n") if x.startswith("[Worklog 생략]")]
        self.assertEqual(len(lines), 1)
        head = f"[Worklog 생략] 주입 상한(claude {lim:,}자)을 넘어 오래된 열린 결정 6건(최근 20건만 남김) 생략 → show로 확인"
        self.assertEqual(lines[0], f"{head} (접은 뒤 {len(text):,}/{lim:,}자. {self.NEAR})")      # 기존 줄에 붙인 한 줄
        self.assertNotIn("[Worklog 크기]", text)
        self.assert_numbers(text, lines[0], {"자": lim})
        unfolded = self.ctx(env=self.lim(chars=len(full) + 200))
        self.assertNotIn("[Worklog 생략]", unfolded)
        self.assertTrue(self.size_line(unfolded).startswith("[Worklog 크기] 주입 "))

    def test_inject_note_never_folds_more(self):                                                   # (k) 2.39.0: 안내 때문에 더 접지 않는다
        self.save({"decisions": [{"text": str(i)} for i in range(21)]})                             # 짧은 결정 21개(> KEEP_OPEN 20)
        n = 9000
        for _ in range(12):
            self.save({"type": "CHECKPOINT", "summary": f"pad{self.n}", "waiting": ["x" * n]})
            full = self.base()
            if len(full) == 9999:
                break
            n += 9999 - len(full)
        self.assertEqual(len(full), 9999)                                                            # 2.38.0이 9,999자로 전하던 주입
        text = self.ctx(env=self.home())                                                             # 기본 상한 10,000자 = 본문 + 1
        self.assertEqual(text, full)                                                                 # 접지 않고(D1 포함) 안내도 넣지 않는다
        self.assertIn("- D1: 0 [U]", text)
        self.assertNotIn("[Worklog 생략]", text)
        self.assertLessEqual(len(text), 10000)
        text = self.ctx(env=self.lim(chars=len(full) + 200))                                         # 여유가 있으면 접지 않은 채 안내만
        self.assertIn("- D1: 0 [U]", text)
        self.assertNotIn("[Worklog 생략]", text)
        self.assertEqual(self.strip_note(text), full)
        self.assertTrue(self.size_line(text).startswith("[Worklog 크기] 주입 "))

    def test_inject_steps_exhausted_over_note_only(self):                                          # (l)
        self.folded_state()
        text = self.ctx(env=self.lim(chars=500))
        self.assertIn("생략 후에도 상한 초과(", text)
        self.assertNotIn(self.NEAR, text)
        self.assertNotIn("[Worklog 크기]", text)
        self.assertEqual(sum(1 for x in text.split("\n") if x.startswith("[Worklog 생략]")), 1)       # 초과 안내 하나만

    def test_inject_last_step_note_without_numbers_or_none(self):                                  # (k) 마지막 단계: 접을 것 없음
        self.pad(1500)
        full = self.base()
        numbered = len(f"[Worklog 크기] 주입 {len(full):,}/{len(full):,}자. {self.NEAR}\n")
        bare = len(f"[Worklog 크기] {self.NEAR}\n")
        text = self.ctx(env=self.lim(chars=len(full) + bare))                                       # 숫자 있는 안내는 넘고, 숫자 없는 안내는 든다
        self.assertLess(bare, numbered)
        self.assertEqual(self.size_line(text), f"[Worklog 크기] {self.NEAR}")
        self.assertEqual(len(text), len(full) + bare)
        text = self.ctx(env=self.lim(chars=len(full) + bare - 1))                                   # 어느 안내도 넘는다: 본문은 상한 안이니 안내 없음
        self.assertEqual(text, full)

    def test_inject_units_and_limit_off(self):                                                     # (m) (p)
        self.pad(600, ch="가")
        full = self.base()
        b = len(full.encode())
        for env in (self.home(inject_limit="off"), self.home(inject_limit={"claude": "off"}), self.lim(chars=None)):
            self.assertEqual(self.ctx(env=env), full)                                                # 상한 끔: 안내 없음
        text = self.ctx(env=self.lim(bytes=b + 300))                                                 # 바이트만
        line = self.size_line(text)
        self.assertRegex(line, r"^\[Worklog 크기\] 주입 [\d,]+/[\d,]+B\. ")
        self.assert_numbers(text, line, {"B": b + 300})
        text = self.ctx(env=self.lim(chars=len(full) * 3, bytes=b + 300))                            # 한글: 바이트만 먼저 닿는다
        line = self.size_line(text)
        self.assertNotIn("자", line.split(".")[0])
        self.assert_numbers(text, line, {"B": b + 300})
        text = self.ctx(env=self.lim(chars=len(full) + 150, bytes=b + 300))                          # 둘 다
        line = self.size_line(text)
        self.assertRegex(line, r"^\[Worklog 크기\] 주입 [\d,]+/[\d,]+자 · [\d,]+/[\d,]+B\. ")
        self.assert_numbers(text, line, {"자": len(full) + 150, "B": b + 300})
        self.assertEqual(self.wl.near_units("x" * 90, {"chars": 100, "bytes": None}), ["chars"])     # 90% 포함
        self.assertEqual(self.wl.near_units("x" * 89, {"chars": 100, "bytes": None}), [])
        self.assertEqual(self.wl.near_units("가" * 30, {"chars": 100, "bytes": 100}), ["bytes"])
        self.assertEqual(self.wl.near_units("x", None), [])

    def test_inject_four_tools(self):                                                              # (n)
        self.pad(1500)
        for tool in ("claude", "codex", "agy", "pi"):
            full = self.base(tool)
            text = self.ctx(tool, self.lim(tool, chars=len(full) + 150))
            line = self.size_line(text)
            lines = text.split("\n")
            if tool == "codex":
                self.assertEqual(lines[2], self.wl.CODEX_SHOW_LINE)                                  # Codex 전용 줄은 머리 끝 그대로
                self.assertEqual(lines[3], line)
            else:
                self.assertEqual(lines[2], line)
            self.assertEqual("\n".join(lines[:lines.index(line)] + lines[lines.index(line) + 1:]), full)  # 안내 줄만 더해졌다
            self.assert_numbers(text, line, {"자": len(full) + 150})

    def test_inject_no_note_off_not_connected_unavailable(self):                                   # (o) 보충 C: 문턱 이상이고 안내가 들어갈 여유가 있는 상한
        def check(text, root):
            lim = len(text) * 10 // 9                                                                # 정확히 90% 안팎, 여유 = 글의 1/9
            self.assertGreaterEqual(lim - len(text), 80)                                             # 숫자 있는 안내가 들어갈 자리가 있다
            self.assertEqual(self.ctx(env=self.lim(chars=lim), root=root), text)
        long = Path(tempfile.mkdtemp()).resolve()
        for i in range(7):
            long = long / (chr(97 + i) * 100)                                                        # 긴 경로: 머리·본문의 root가 길어진다
        long.mkdir(parents=True)
        self.ok(run(self.root, "off", extra=["--quote", "꺼", "--reason", "점검 " * 300]))
        off = self.ctx(env=self.home(inject_limit="off"), root=self.root)
        self.assertIn("| OFF |", off)
        check(off, self.root)
        nc = self.ctx(env=self.home(inject_limit="off"), root=long)
        self.assertIn("NOT_CONNECTED", nc)
        check(nc, long)
        v1 = long / "v1"
        (v1 / ".worklog").mkdir(parents=True)
        (v1 / ".worklog/events.jsonl").write_text("")
        un = self.ctx(env=self.home(inject_limit="off"), root=v1)
        self.assertIn("| UNAVAILABLE |", un)
        check(un, v1)

    def unseen_case(self):
        """A ledger with 4 events the session has not seen; returns (session, seen(root), restore(), n_events, probe, twin):
        probe = the injection with the limit off (its read mark undone by restore), twin = a copy for the 2.38.0 core."""
        self.save({"decisions": [{"text": "a"}], "waiting": ["x" * 3000]})
        session = "seen1"
        use(self.root, session=session, tool="claude")
        seen = lambda root: json.loads(session_file(root, f"claude_{session}").read_text())["last_seen"]["t"]
        for i in range(4):
            self.save({"type": "CHECKPOINT", "summary": f"못 본 사건 {i} " + "나" * 70})
        twin = Path(tempfile.mkdtemp()).resolve() / "twin"
        shutil.copytree(self.root, twin)                                                             # 같은 원장·세션 파일(2.38.0 코어용)
        pristine = twin.parent / "sessions"
        shutil.copytree(self.root / ".worklog/sessions", pristine)                                    # 주입 전 세션 파일(되돌리기용)

        def restore():
            shutil.rmtree(self.root / ".worklog/sessions")
            shutil.copytree(pristine, self.root / ".worklog/sessions")
        n_events = len((self.d / "works/t/events.jsonl").read_text().splitlines())
        r, out = hook(self.root, "hook", session=session, tool="claude", env=self.home(inject_limit="off"))
        probe = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        restore()
        return session, seen, restore, n_events, probe, twin

    def test_inject_unseen_read_mark_as_2380(self):                                                # 보충 ④: 안내가 붙어도 읽음 처리·단계는 그대로
        session, seen, restore, n_events, probe, twin = self.unseen_case()
        before = seen(self.root)
        self.assertLess(before, n_events)                                                            # 주입 전: 못 본 사건이 있다
        lim = len(probe) + 200
        r, out = hook(self.root, "hook", session=session, tool="claude", env=self.lim(chars=lim))
        text = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("## 이 세션이 아직 못 본 사건", text)                                         # 접지 않았다(못 본 사건 절이 남음)
        self.assertNotIn("[Worklog 생략]", text)
        self.size_line(text)                                                                         # 안내는 붙었다
        self.assertEqual(self.strip_note(text), probe)
        self.assertEqual(seen(self.root), n_events)                                                  # 0단계: 주입 뒤 사건 수까지 읽음
        restore()
        tight = len(probe) - 300                                                                     # 본문이 넘어 4단계까지: 못 본 사건은 읽지 않음
        r, out = hook(self.root, "hook", session=session, tool="claude", env=self.lim(chars=tight))
        text = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("## 이 세션이 아직 못 본 사건", text)
        self.assertEqual(seen(self.root), before)

    def test_inject_unseen_read_mark_same_as_2380_core(self):                                      # 보충 ④: 2.38.0 코어(07c1b45)와 직접 대조
        old = old_core("07c1b45")
        if not old:
            self.skipTest("git show 07c1b45:core/wl.py 불가(2.38.0 코어 커밋이 없는 클론)")
        session, seen, restore, n_events, probe, twin = self.unseen_case()
        for lim in (len(probe) + 200, len(probe) - 300):                                              # 0단계(안내 붙음)·4단계
            restore()
            shutil.rmtree(twin / ".worklog/sessions")
            shutil.copytree(self.root / ".worklog/sessions", twin / ".worklog/sessions")
            r, out = hook(self.root, "hook", session=session, tool="claude", env=self.lim(chars=lim))
            new = json.loads(out)["hookSpecificOutput"]["additionalContext"]
            p = subprocess.run([sys.executable, "-B", str(old), "hook", "--tool", "claude"], input=json.dumps({"cwd": str(twin), "session_id": session}),
                               capture_output=True, text=True, env=dict(clean_env(), **self.lim(chars=lim)), cwd=tempfile.gettempdir())
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"].replace(str(twin), str(self.root)),
                             self.strip_note(new), lim)
            self.assertEqual(seen(twin), seen(self.root), lim)                                       # 같은 읽음 처리

    def test_strip_note_keeps_body_lines(self):                                                    # 보충 N3: 본문의 같은 접두 줄은 지우지 않는다
        (self.d / "project.md").write_text("[Worklog 크기] 사용자가 적은 줄\n" + "z" * 2000 + "\n")
        self.pad(1500)
        full = self.base()
        self.assertIn("\n[Worklog 크기] 사용자가 적은 줄\n", full)
        self.assertEqual(self.strip_note(full), full)                                                # 안내가 없으면 그대로
        text = self.ctx(env=self.lim(chars=len(full) + 200))
        self.assertEqual(text.count("[Worklog 크기] "), 2)                                           # 안내 줄 + 본문의 줄
        self.assertEqual(self.strip_note(text), full)
        self.assertIn("\n[Worklog 크기] 사용자가 적은 줄\n", self.strip_note(text))

    def hand_edit_waiting(self, value):
        self.save({"waiting": ["w"]})
        path = self.d / "works/t/events.jsonl"
        lines = path.read_text().splitlines()
        last = json.loads(lines[-1])
        last["changes"]["waiting"] = value
        path.write_text("\n".join(lines[:-1] + [json.dumps(last, separators=(",", ":"))]) + "\n")  # ensure_ascii: \ud800 그대로 여섯 글자
        return path, len(lines)

    def test_save_result_unpaired_surrogate_utf8(self):                                            # 보충 N1
        for value in ([{"label": "\ud800"}], [{"label": "\udc80"}]):
            self.setUp()
            path, n = self.hand_edit_waiting(value)
            self.assertIn("\\ud", path.read_text().splitlines()[-1])
            env = dict(clean_env(), WL_TOOL="codex", WL_SESSION_ID="s1")
            p = subprocess.run([sys.executable, "-B", str(WL), "save", "--root", str(self.root)], capture_output=True, env=env,
                               input=json.dumps({"type": "RESULT", "summary": "repair", "waiting": ["ok"]}).encode())
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            out = json.loads(p.stdout.decode("utf-8", errors="strict"))                              # 엄격한 UTF-8
            self.assertEqual((out["ok"], out["waiting_added"]), (True, ["ok"]))
            self.assertEqual(out["waiting_dropped"], value)
            self.assertEqual(len(path.read_text().splitlines()), n + 1)
        self.setUp()
        path, n = self.hand_edit_waiting([{"label": "한글😀"}])                                        # 대조군: 정상 글자는 이스케이프 없이
        env = dict(clean_env(), WL_TOOL="codex", WL_SESSION_ID="s1")
        p = subprocess.run([sys.executable, "-B", str(WL), "save", "--root", str(self.root)], capture_output=True, env=env,
                           input=json.dumps({"type": "RESULT", "summary": "repair", "waiting": ["ok"]}).encode())
        self.assertEqual(p.returncode, 0, p.stderr)
        raw = p.stdout.decode("utf-8", errors="strict")
        self.assertIn('"label": "한글😀"', raw)
        self.assertNotIn("\\u", raw)
        self.assertEqual(json.loads(raw)["waiting_added"], ["ok"])

    # --- 안내를 뺀 글 = 접기 규칙만 적용한 글 ((가)(나)) ---
    NOTE_TAIL = re.compile(r" \((?:접은 뒤 [^()]*\. )?상한에 가깝다: 사용자에게 결정 닫기·대기 정리를 제안한다\)$")

    def strip_note(self, text):
        """The text without the size line: only where it is written — the one line right after the head lines (before the
        body, which starts with a "## " line or the path alias line) or the tail of the [Worklog 생략] line there."""
        lines = text.split("\n")
        for i, x in enumerate(lines):
            if i >= 2 and (x.startswith("## ") or x.startswith("경로 별칭(")):
                break                                                                                # 본문: 그 안의 같은 접두는 건드리지 않는다
            if i >= 2 and x.startswith("[Worklog 크기] "):
                return "\n".join(lines[:i] + lines[i + 1:])
            if i >= 2 and x.startswith("[Worklog 생략]"):
                lines[i] = self.NOTE_TAIL.sub("", x)
                return "\n".join(lines)
        return text

    def fold_only_core(self):
        """This core with NEAR_RATIO never reached: the folding rules alone (a copy in its own core/ folder, as old_core)."""
        src = WL.read_text(encoding="utf-8")
        self.assertEqual(src.count("NEAR_RATIO = (9, 10)"), 1)
        dest = Path(tempfile.mkdtemp()) / "core"
        dest.mkdir()
        (dest / "wl.py").write_text(src.replace("NEAR_RATIO = (9, 10)", "NEAR_RATIO = (2, 1)"), encoding="utf-8")
        return dest / "wl.py"

    def sweep(self, ref, unit, tool="claude"):
        session = f"sw{self.n}"
        self.n += 1
        use(self.root, session=session, tool=tool)
        def get(core, lim):
            env = dict(clean_env(), **self.lim(tool, **{unit: lim}))
            p = subprocess.run([sys.executable, "-B", str(core), "hook", "--tool", tool], input=json.dumps({"cwd": str(self.root), "session_id": session}),
                               capture_output=True, text=True, env=env, cwd=tempfile.gettempdir())
            self.assertEqual(p.returncode, 0, p.stderr)
            return json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]
        full = get(WL, 10 ** 7)
        size = (lambda t: len(t)) if unit == "chars" else (lambda t: len(t.encode()))
        notes = 0
        for lim in range(size(full) - 5, size(full) + (81 if unit == "chars" else 201)):              # 바이트: 안내 줄(한글)이 80B보다 길다
            new, old = get(WL, lim), get(ref, lim)
            self.assertEqual(self.strip_note(new), old, lim)                                         # (가) 안내를 빼면 같은 글
            if size(old) <= lim:
                self.assertLessEqual(size(new), lim, lim)                                            # (나) 들던 주입은 그대로 든다
            notes += new != old
        self.assertGreater(notes, 0, (unit, size(full)))                                             # 훑는 동안 안내가 실제로 붙었다

    def sweep_ledgers(self, ref):
        self.pad(3000)                                                                               # 접히지 않는 원장
        self.sweep(ref, "chars")
        self.folded_state(wait="y" * 3000)                                                          # 접히는 원장(결정 31개)
        self.sweep(ref, "chars")
        self.save({"type": "CHECKPOINT", "summary": "한글", "waiting": ["가" * 1500]})               # 바이트 단위
        self.sweep(ref, "bytes")

    def test_inject_sweep_note_removed_equals_fold_rules(self):                                    # 보충 A②
        self.sweep_ledgers(self.fold_only_core())

    def test_inject_sweep_note_removed_equals_2380_core(self):                                     # 보충 A③
        old = old_core("07c1b45")
        if not old:
            self.skipTest("git show 07c1b45:core/wl.py 불가(2.38.0 코어 커밋이 없는 클론)")
        self.sweep_ledgers(old)

    def test_save_result_survives_null_waiting(self):                                              # 보충 B
        self.save({"waiting": ["w"]})
        path = self.d / "works/t/events.jsonl"
        lines = path.read_text().splitlines()
        last = json.loads(lines[-1])
        last["changes"]["waiting"] = None                                                            # 손으로 고친 원장: null
        path.write_text("\n".join(lines[:-1] + [json.dumps(last, ensure_ascii=False, separators=(",", ":"))]) + "\n")
        r, raw = run(self.root, "save", {"type": "RESULT", "summary": "repair", "waiting": ["ok"]})
        self.assertEqual(r, 0, raw)
        out = json.loads(raw)
        self.assertEqual((out["ok"], out["waiting_added"], out["waiting_count"]), (True, ["ok"], 1))
        self.assertFalse({"waiting_dropped", "waiting_dropped_n"} & set(out))
        self.assertEqual(len(path.read_text().splitlines()), len(lines) + 1)
        self.assertEqual(self.state()["waiting"], ["ok"])
        self.assertEqual(self.state()["seq"], len(lines) + 1)

    def test_inject_no_note_on_duplicate_and_agy_repeat(self):                                     # 보충 3②
        self.pad(1500)
        full = self.base()
        env = self.lim(chars=len(full) + 150)
        use(self.root, session="dup", tool="claude")
        r, first = hook(self.root, "hook", session="dup", tool="claude", env=env, source="startup")
        self.assertIn(self.NEAR, json.loads(first)["hookSpecificOutput"]["additionalContext"])        # 첫 번째는 안내
        r, second = hook(self.root, "hook", session="dup", tool="claude", env=env, source="startup")
        self.assertEqual((r, second), (0, ""))                                                       # 중복 SessionStart: 아무것도 내지 않는다
        full_agy = self.base("agy")
        env = self.lim("agy", chars=len(full_agy) + 150)
        use(self.root, session="ag", tool="agy")
        r, first = hook(self.root, "hook", session="ag", tool="agy", env=env)
        self.assertIn(self.NEAR, json.loads(first)["injectSteps"][0]["systemMessage"]["systemMessage"])
        r, second = hook(self.root, "hook", session="ag", tool="agy", env=env)
        self.assertEqual(r, 0)
        self.assertNotIn(self.NEAR, second)
        self.assertNotIn("injectSteps", second)                                                      # agy 반복 SessionStart: 빈 응답

    def test_inject_folded_last_step_exceptions(self):                                             # 보충 3③
        self.folded_state(wait="x" * 3000)
        full = self.base()
        lim0 = len(full) - 100
        t0 = self.ctx(env=self.lim(chars=lim0))
        line0 = next(x for x in t0.split("\n") if x.startswith("[Worklog 생략]"))
        suffix0 = line0[line0.index(" (접은 뒤 "):]
        base0 = len(t0) - len(suffix0)                                                               # 안내 없는 접힌 글의 길이(상한 숫자 자리수가 같은 범위)
        omit = lambda lim: f"[Worklog 생략] 주입 상한(claude {lim:,}자)을 넘어 오래된 열린 결정 6건(최근 20건만 남김) 생략 → show로 확인"
        bare = f" ({self.NEAR})"
        lim = base0 + len(bare)                                                                      # 숫자 있는 안내는 넘고 숫자 없는 안내는 든다
        self.assertEqual(len(f"{lim:,}"), len(f"{lim0:,}"))
        text = self.ctx(env=self.lim(chars=lim))
        self.assertEqual(next(x for x in text.split("\n") if x.startswith("[Worklog 생략]")), omit(lim) + bare)
        self.assertEqual(len(text), lim)
        text = self.ctx(env=self.lim(chars=lim - 1))                                                 # 숫자 없는 안내도 넘는다: 안내 없음
        self.assertEqual(next(x for x in text.split("\n") if x.startswith("[Worklog 생략]")), omit(lim - 1))
        self.assertNotIn(self.NEAR, text)
        self.assertNotIn("상한 초과", text)
        self.assertLessEqual(len(text), lim - 1)
        text = self.ctx(env=self.lim(chars=base0 - 1))                                               # 본문 자체가 넘는다: 초과 안내 하나만
        self.assertIn("생략 후에도 상한 초과(", text)
        self.assertNotIn(self.NEAR, text)
        self.assertEqual(sum(1 for x in text.split("\n") if x.startswith("[Worklog 생략]")), 1)

    def test_multiset_diff_non_string_items(self):                                                 # 보충 4
        md = self.wl.multiset_diff
        self.assertEqual(md(["a", {"k": 1}, ["x"], "a"], ["a", {"k": 1}]), ([["x"], "a"], []))
        self.assertEqual(md([{"k": 1, "j": 2}], [{"j": 2, "k": 1}]), ([], []))                      # 같은 객체는 짝지어진다
        self.assertEqual(md(["{\"k\": 1}"], [{"k": 1}]), (["{\"k\": 1}"], [{"k": 1}]))              # 글자와 객체는 다르다
        self.assertEqual(md(["A", "A", "B"], ["A", "B"]), (["A"], []))                               # 문자열만: 전과 같다
        self.save({"waiting": ["w"]})
        path = self.d / "works/t/events.jsonl"
        lines = path.read_text().splitlines()
        last = json.loads(lines[-1])
        last["changes"]["waiting"] = ["w", {"손": "고침"}]                                            # 손으로 고친 원장
        path.write_text("\n".join(lines[:-1] + [json.dumps(last, ensure_ascii=False, separators=(",", ":"))]) + "\n")
        out = self.save({"waiting": ["w2"]})
        self.assertEqual((out["waiting_dropped"], out["waiting_added"], out["waiting_dropped_n"]), (["w", {"손": "고침"}], ["w2"], 2))


class Release2390AgyNoteTest(Base):
    """2.39.0 (agy): a resumed agy conversation gets no SessionStart, so the PreInvocation that starts a turn carries the size
    line of the SessionStart injection (injectSteps, one line) once per conversation and current work (session size_noted)."""
    NEAR = Release2390Test.NEAR
    save, home, lim, pad, folded_state = (Release2390Test.save, Release2390Test.home, Release2390Test.lim, Release2390Test.pad,
                                          Release2390Test.folded_state)

    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.d = self.root / ".worklog"
        self.ok(new_work(self.root, "t"))
        self.n = 0

    def call(self, cmd, tool="agy", session="c1", env=None, core=WL, root=None, **event):
        """A hook as the tool runs it (agy: hooks.json payload) with any core; (exit code, stdout)."""
        root = root or self.root
        base = ({"conversationId": session, "workspacePaths": [str(root)], "modelName": "x"} if tool == "agy"
                else {"cwd": str(root), "session_id": session})
        p = subprocess.run([sys.executable, "-B", str(core), cmd, "--tool", tool], input=json.dumps(dict(base, **event)),
                           capture_output=True, text=True, env=dict(clean_env(), **(env or {})), cwd=tempfile.gettempdir())
        return p.returncode, p.stdout

    def turn(self, env, session="c1", inv=0, steps=1, **kw):
        r, out = self.call("turn-start", session=session, env=env, invocationNum=inv, initialNumSteps=steps, **kw)
        self.assertEqual(r, 0, out)
        return json.loads(out)

    def note(self, out):
        self.assertEqual(list(out), ["injectSteps"], out)
        self.assertEqual(len(out["injectSteps"]), 1, out)
        text = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertTrue(text.endswith("\n") and text.count("\n") == 1, repr(text))                    # 한 줄, 끝 줄바꿈 하나
        return text[:-1]

    def end_turn(self, session="c1"):
        self.ok(run(self.root, "skip", session=session, tool="agy", extra=["읽기"]))
        self.assertEqual(self.call("stop-hook", session=session, terminationReason="NO_TOOL_CALL")[1].strip(), "{}")

    def sess(self, session="c1", tool="agy"):
        return json.loads(session_file(self.root, f"{tool}_{session}").read_text())

    def injection_text(self, env, session="c1"):
        r, out = self.call("hook", session=session, env=env)
        self.assertEqual(r, 0, out)
        return json.loads(out)["injectSteps"][0]["systemMessage"]["systemMessage"]

    def probe(self, env, wid="t"):
        """The agy injection for a fresh session that used the work."""
        self.n += 1
        session = f"f{self.n}"
        use(self.root, wid, session=session, tool="agy")
        return self.injection_text(env, session)

    def full(self, wid="t"):
        """The agy injection with the limit off (the size the limits are set from)."""
        return self.probe(self.home(inject_limit="off"), wid)

    def near_case(self):
        self.pad(1500)
        env = self.lim("agy", chars=len(self.full()) + 150)
        use(self.root, session="c1", tool="agy")
        return env

    def test_agy_turn_note_unfolded_same_as_injection_line(self):                                  # (a)
        env = self.near_case()
        line = self.note(self.turn(env))
        self.assertEqual(self.sess()["size_noted"], ["t"])
        self.assertEqual(self.sess()["turn"], 1)
        text = self.injection_text(env)                                                              # 같은 세션의 SessionStart 주입
        want = [x for x in text.split("\n") if x.startswith("[Worklog 크기]")]
        self.assertEqual([line], want)
        self.assertRegex(line, r"^\[Worklog 크기\] 주입 [\d,]+/[\d,]+자\. " + re.escape(self.NEAR) + "$")

    def test_agy_turn_note_folded(self):                                                           # (b)
        self.folded_state(wait="x" * 3000)
        lim = len(self.full()) - 100
        env = self.lim("agy", chars=lim)
        use(self.root, session="c1", tool="agy")
        line = self.note(self.turn(env))
        text = self.injection_text(env)
        omitted = [x for x in text.split("\n") if x.startswith("[Worklog 생략]")]
        self.assertEqual(len(omitted), 1, text)
        m = re.fullmatch(r"\[Worklog 생략\] .* 생략 → show로 확인 \((접은 뒤 [\d,]+/[\d,]+자\. .*)\)", omitted[0])
        self.assertTrue(m, omitted[0])
        self.assertEqual(line, "[Worklog 크기] " + m.group(1))
        self.assertEqual(line, f"[Worklog 크기] 접은 뒤 {len(text):,}/{lim:,}자. {self.NEAR}")
        self.assertNotIn("[Worklog 생략]", line)

    def test_agy_turn_note_once_per_conversation(self):                                            # (c)
        env = self.near_case()
        self.note(self.turn(env))
        for turn in (3, 5):                                                                          # Stop과 턴 시작이 하나씩 올린다
            self.end_turn()
            self.assertEqual(self.turn(env), {})
            self.assertEqual((self.sess()["turn"], self.sess()["size_noted"]), (turn, ["t"]))

    def test_agy_turn_note_duplicate_and_later_preinvocations(self):                               # (d)
        env = self.near_case()
        self.note(self.turn(env, inv=0, steps=1))
        self.assertEqual(self.turn(env, inv=0, steps=1), {})                                         # 이중 등록으로 다시 온 같은 호출
        self.assertEqual(self.turn(env, inv=1, steps=3), {})                                         # 같은 턴의 뒤 모델 호출
        self.assertEqual(self.turn(env, inv=1, steps=3), {})
        s = self.sess()
        self.assertEqual((s["turn"], s["in_turn"], s["agy_pre"]), (1, True, "1/3"))
        # 안내가 나가기 전 턴: 같은 턴의 뒤 호출은 문턱을 넘어도 내지 않는다(턴을 올리는 호출에서만)
        use(self.root, session="c2", tool="agy")
        self.assertEqual(self.turn(self.home(inject_limit="off"), session="c2"), {})
        self.assertEqual(self.turn(env, session="c2", inv=1, steps=3), {})
        self.assertNotIn("size_noted", self.sess("c2"))

    def test_agy_turn_no_note_cases_session_as_before(self):                                       # (e)
        old = old_core("9d43676")
        if not old:
            self.skipTest("git show 9d43676:core/wl.py 불가")
        self.pad(1500)
        full = self.full()
        use(self.root, session="c1", tool="agy")
        cases = {"문턱 바로 아래": self.lim("agy", chars=len(full) * 10 // 9 + 2), "상한 끔(전체)": self.home(inject_limit="off"),
                 "상한 끔(agy)": self.home(inject_limit={"agy": "off"}), "초과 안내": self.lim("agy", chars=500)}
        self.assertGreater((len(full) * 10 // 9 + 2) * 9, len(full) * 10)                           # 문턱 아래임을 확인
        self.assertIn("상한 초과(", self.probe(cases["초과 안내"]))
        for name, env in cases.items():
            self.assertEqual(self.same_as_old(old, "agy", "c1", env), {}, name)
        use(self.root, session="c3", tool="codex")                                                   # 현재 작업 없음(c9는 use 안 함)
        self.assertEqual(self.same_as_old(old, "agy", "c9", self.lim("agy", chars=len(full) + 150)), {}, "현재 작업 없음")
        self.ok(run(self.root, "off", extra=["--quote", "꺼"]))
        before = session_file(self.root, "agy_c1").read_bytes()
        self.assertEqual(self.turn(self.lim("agy", chars=len(full) + 150)), {})                     # OFF: 세션 파일 그대로
        self.assertEqual(session_file(self.root, "agy_c1").read_bytes(), before)
        nc = Path(tempfile.mkdtemp()).resolve()
        r, out = self.call("turn-start", root=nc, env=self.lim("agy", chars=10), invocationNum=0)  # 연결 안 된 폴더
        self.assertEqual((r, json.loads(out)), (0, {}))
        self.assertFalse((nc / ".worklog").exists())

    def norm(self, s):
        s = dict(s, hooks_seen={k: "T" for k in s["hooks_seen"]})
        s["hook_keys"] = {k: v.rpartition("@")[0] if "@" in v else v for k, v in s["hook_keys"].items()}
        return s

    def same_as_old(self, old, tool, session, env, cmd="turn-start", **event):
        """Runs cmd with this core, then (session files restored) with the 9d43676 core: same stdout, same session files
        (times aside). Returns the parsed output (agy) or the raw stdout."""
        sess = self.d / "sessions"
        snap = Path(tempfile.mkdtemp()) / "s"
        shutil.copytree(sess, snap)
        event = event or ({"invocationNum": 0, "initialNumSteps": 1} if tool == "agy" else {})
        outs, files = [], []
        for core in (WL, old):
            shutil.rmtree(sess)
            shutil.copytree(snap, sess)
            r, out = self.call(cmd, tool=tool, session=session, env=env, core=core, **event)
            self.assertEqual(r, 0, out)
            outs.append(out.replace(str(Path(core).resolve()), "<core>"))                         # Stop 안내문의 skip 명령 경로
            files.append({p.name: {k: v for k, v in self.norm(json.loads(p.read_text())).items() if k != "agy_recent"}
                          for p in sorted(sess.glob("*.json"))})                                     # agy_recent: 2.39.0의 agy 새 키
        self.assertEqual(outs[0], outs[1], (tool, session))
        self.assertEqual(files[0], files[1], (tool, session))
        return json.loads(outs[0]) if tool == "agy" and cmd == "turn-start" else outs[0]

    def test_agy_turn_note_again_after_work_change(self):                                          # (f)
        self.ok(new_work(self.root, "u", session="s2"))
        for session in ("s1", "s2"):
            self.save({"decisions": [{"text": f"결정 {i} " + "가" * 20} for i in range(5)], "waiting": ["x" * 1500]}, session=session)
        sizes = [len(self.full(wid)) for wid in ("t", "u")]
        lim = max(sizes) + 150
        self.assertTrue(all(x * 10 >= lim * 9 for x in sizes), (sizes, lim))
        env = self.lim("agy", chars=lim)
        use(self.root, "t", session="c1", tool="agy")
        self.note(self.turn(env))
        self.end_turn()
        self.assertEqual(self.turn(env), {})
        use(self.root, "u", session="c1", tool="agy")                                                # 다른 작업으로 바꿈
        self.end_turn()
        self.note(self.turn(env))
        self.assertEqual(self.sess()["size_noted"], ["t", "u"])
        self.end_turn()
        self.assertEqual(self.turn(env), {})
        use(self.root, "t", session="c1", tool="agy")                                                # 다시 t: 이 대화에서 이미 안내했다
        self.end_turn()
        self.assertEqual(self.turn(env), {})
        self.assertEqual(self.sess()["size_noted"], ["t", "u"])

    def test_agy_turn_note_reads_only(self):                                                       # (g)
        self.pad(1500)
        env0 = self.home()
        use(self.root, session="c1", tool="agy")
        (self.root / "a.bin").write_bytes(b"\x00")
        self.ok(run(self.root, "save", {"type": "RESULT", "summary": "art", "artifacts": [{"path": "a.bin"}]}, session="c1", tool="agy"))
        self.call("hook", session="c1", env=self.home(inject_limit="off"))                          # 대화 시작의 SessionStart(턴 0)
        (self.root / "a.bin").unlink()                                                               # 그 뒤 없어진 이 세션의 산출물
        run(self.root, "show")                                                                       # s1이 c1의 사건을 읽은 뒤 저장한다
        for i in range(3):
            self.save({"type": "CHECKPOINT", "summary": f"못 본 사건 {i}"})                           # 다른 세션의 사건: 못 본 사건 절
        self.ok(run(self.root, "save", {"type": "CHECKPOINT", "summary": "그 뒤 사건"}))
        h = Path(env0["WL_HOME"])
        cache = {"checked_at": self.wl_now(), "latest": "9.9.9"}                                     # 갱신 알림 줄(캐시만)
        (h / "update.json").write_text(json.dumps(cache))
        (h / "config.json").write_text(json.dumps(dict(json.loads((h / "config.json").read_text()), update="notify")))
        sess, snap = self.d / "sessions", Path(tempfile.mkdtemp()) / "s"
        shutil.copytree(sess, snap)
        session_file(self.root, "agy_c1").write_text(json.dumps(dict(self.sess(), turn=1)))          # 턴 0의 두 번째 SessionStart로 보지 않게
        size = len(self.injection_text(dict(env0, WL_HOME=str(self.home(inject_limit="off")["WL_HOME"]))))  # 갱신 줄 없는 크기
        shutil.rmtree(sess)
        shutil.copytree(snap, sess)                                                                  # 잰 SessionStart의 읽음 처리를 되돌린다
        line_len = len(self.wl_line_guess())
        (h / "config.json").write_text(json.dumps({"update": "notify", "inject_limit": {"agy": {"chars": size + line_len + 150, "bytes": None}}}))
        before = self.sess()
        line = self.note(self.turn(env0))
        after = self.sess()
        self.assertEqual(after["last_seen"], before["last_seen"])
        self.assertEqual(after["hooks_seen"]["SessionStart"], before["hooks_seen"]["SessionStart"])
        self.assertEqual((before["missing_noted"], after["missing_noted"]), ([], []))              # 산출물 없음 안내를 적지 않았다
        self.assertEqual(json.loads((h / "update.json").read_text()), cache)                         # 갱신 확인을 띄우지 않았다
        text = self.injection_text(env0)                                                             # 이제 SessionStart가 온다면
        self.assertIn("[Worklog 갱신 안내] v9.9.9", text)
        self.assertIn("못 본 사건", text)
        self.assertIn("[Worklog 산출물 없음]", text)
        self.assertEqual([x for x in text.split("\n") if x.startswith("[Worklog 크기]")], [line])     # 같은 글·같은 숫자

    def wl_line_guess(self):
        """The update line the cache above gives (its length goes into the limit)."""
        wl = load_wl()
        return wl.core_update_line({"latest": "9.9.9"})

    def wl_now(self):
        return load_wl().now()

    def test_other_tools_turn_start_as_before(self):                                               # (h)
        old = old_core("9d43676")
        if not old:
            self.skipTest("git show 9d43676:core/wl.py 불가")
        self.pad(1500)
        full = self.full()
        for tool in ("claude", "codex", "pi"):
            use(self.root, session="k1", tool=tool)
            env = self.lim(tool, chars=len(full) + 150)
            for event in ({}, {"prompt_id": "p1"}, {"prompt_id": "p1"}):                             # 같은 프롬프트 두 번 포함
                out = self.same_as_old(old, tool, "k1", env, **event)
                self.assertEqual(out, "")
                self.call("turn-start", tool=tool, session="k1", env=env, **event)                   # 다음 비교의 상태로 진행
            self.assertNotIn("size_noted", self.sess("k1", tool))

    def test_agy_turn_note_old_session_file(self):                                                 # (i)
        env = self.near_case()
        path = session_file(self.root, "agy_c1")
        s = json.loads(path.read_text())
        path.write_text(json.dumps({"current_work": "t", "last_seen": s["last_seen"], "hooks_seen": {}, "turn": 0}))  # 옛 세션 파일
        self.note(self.turn(env))
        self.assertEqual((self.sess()["turn"], self.sess()["size_noted"]), (1, ["t"]))
        for bad in (5, {"t": 1}, [3, None]):                                                         # 이상한 값: 안내한 것 없음으로 읽는다
            path.write_text(json.dumps(dict(self.sess(), size_noted=bad, turn=0, in_turn=False, agy_pre=None)))
            self.note(self.turn(env))
            self.assertEqual(self.sess()["size_noted"], ["t"], bad)
        path.write_text(json.dumps(dict(self.sess(), size_noted="t", turn=0, in_turn=False, agy_pre=None)))  # 앞 판이 쓴 문자열
        self.assertEqual(self.turn(env), {})                                                         # 한 항목 목록으로 읽어 다시 내지 않는다
        path.write_text(json.dumps(dict(self.sess(), size_noted="u", turn=0, in_turn=False, agy_pre=None)))
        self.note(self.turn(env))
        self.assertEqual(self.sess()["size_noted"], ["u", "t"])
        path.write_text(json.dumps(dict(self.sess(), size_noted=["t", "t"], turn=0, in_turn=False, agy_pre=None)))
        self.assertEqual(self.turn(env), {})

    def test_agy_turn_note_failure_counts_turn(self):                                              # (j)
        env = self.near_case()
        path = self.d / "works/t/events.jsonl"
        good = path.read_bytes()
        path.write_bytes(good + b"{not json}\n")                                                    # 원장 읽기 오류
        r, out = self.call("turn-start", env=env, invocationNum=0, initialNumSteps=1)
        self.assertEqual((r, out.strip()), (0, "{}"))
        self.assertEqual(self.sess()["turn"], 1)
        self.assertNotIn("size_noted", self.sess())
        path.write_bytes(good)                                                                       # 고친 뒤 다음 턴: 그때 낸다
        self.end_turn()
        self.note(self.turn(env))

    def test_cmd_hook_same_as_9d43676(self):                                                       # (k)
        old = old_core("9d43676")
        if not old:
            self.skipTest("git show 9d43676:core/wl.py 불가")
        self.folded_state(wait="x" * 3000)
        full = self.full()
        for tool in ("claude", "codex", "agy", "pi"):
            for name, chars in (("미접힘", len(full) + 300), ("접힘", len(full) - 100), ("초과", 500)):
                self.n += 1
                session = f"k{self.n}"
                use(self.root, session=session, tool=tool)
                out = self.same_as_old(old, tool, session, self.lim(tool, chars=chars), cmd="hook", source="startup")
                want = {"미접힘": "[Worklog 크기] 주입", "접힘": "생략 → show로 확인 (", "초과": "상한 초과("}[name]
                self.assertIn(want, out, (tool, name))

    def test_fit_injection_folded_line_without_numbers(self):                                      # (b) 보충: 숫자가 들지 않는 접힌 안내
        wl = load_wl()
        head, text, omitted = "H\n", "본문\n" * 700, ["오래된 열린 결정 6건(최근 20건만 남김)"]
        lim = {"chars": 0, "bytes": None}
        omit = f"[Worklog 생략] 주입 상한(agy {{n}}자)을 넘어 {omitted[0]} 생략 → show로 확인"
        base = len(head) + len(omit.format(n="9,999")) + 1 + len(text)
        lim["chars"] = base + len(f" ({self.NEAR})")                                                  # 숫자 없는 꼬리만 든다
        with mock.patch.object(wl, "inject_limit", return_value=lim):
            body, level, line = wl.fit_injection("agy", head, lambda level: (text, omitted), text, omitted)
        self.assertEqual(level, 0)
        self.assertEqual(line, f"[Worklog 크기] {self.NEAR}")
        self.assertIn(f"생략 → show로 확인 ({self.NEAR})\n", body)
        self.assertEqual(len(body), lim["chars"])

    def test_agy_turn_note_core_fault_traced_on_stderr(self):                                      # 예외 범위: 그 밖의 예외도 훅은 통과
        wl = load_wl()
        env = self.near_case()
        args = Namespace(tool="agy", root=str(self.root), root_explicit=False)
        event = json.dumps({"conversationId": "c1", "workspacePaths": [str(self.root)], "invocationNum": 0, "initialNumSteps": 1})
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(wl, "turn_size_note", side_effect=KeyError("x")), mock.patch.object(sys, "stdin", io.StringIO(event)), \
                mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            wl.cmd_turn_start(args)
        self.assertEqual(out.getvalue(), "{}\n")
        self.assertIn("크기 안내를 건너뜀(KeyError", err.getvalue())
        self.assertEqual(self.sess()["turn"], 1)
        self.assertNotIn("size_noted", self.sess())


class Release2390AgyStopTest(Base):
    """2.39.0 fix: agy sends executionNum 0 for the Stop of every turn (measured 2026-11-24). agy_stop now lasts only until
    the next new PreInvocation, so every turn's Stop is judged; a duplicate delivery (second hook registration) still is not."""
    call, norm, same_as_old = Release2390AgyNoteTest.call, Release2390AgyNoteTest.norm, Release2390AgyNoteTest.same_as_old
    BLOCK = "continue"

    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.d = self.root / ".worklog"
        self.ok(new_work(self.root, "t", session="s0"))
        self.core = WL

    def ev(self, cmd, twice=False, **event):
        outs = []
        for _ in range(2 if twice else 1):
            r, out = self.call(cmd, core=self.core, **event)
            self.assertEqual(r, 0, out)
            outs.append(json.loads(out) if out.strip() else None)
        return outs

    def pre(self, inv, steps, twice=False):
        return self.ev("turn-start", twice, invocationNum=inv, initialNumSteps=steps)

    def stop(self, n=0, reason="NO_TOOL_CALL", twice=False):
        return self.ev("stop-hook", twice, executionNum=n, terminationReason=reason, continuationActive=False, fullyIdle=True)  # 실측: 다시 돈 뒤에도 false

    def sess(self):
        return json.loads(session_file(self.root, "agy_c1").read_text())

    def save(self, n):
        r, out = run(self.root, "save", {"type": "REQUEST", "summary": f"턴 {n}", "quote": "q"}, session="c1", tool="agy")
        self.assertEqual(r, 0, out)

    def first_turn(self, twice=False):
        self.ev("hook", twice)                                                                      # 새 대화의 SessionStart
        self.pre(0, 1, twice)
        use(self.root, session="c1", tool="agy")
        self.save(1)
        self.assertEqual(self.stop(twice=twice), [{}] * (2 if twice else 1))
        return 4                                                                                     # 다음 턴의 initialNumSteps

    def blocked_turn_with_reentry(self, steps, twice=False):
        """A turn without save as agy runs it: Stop 0 blocks → agy goes on (new PreInvocation) → Stop 1 passes."""
        self.pre(0, steps, twice)
        out = self.stop(twice=twice)
        self.assertEqual(out[0]["decision"], self.BLOCK, out)
        if twice:
            self.assertEqual(out[1], {})                                                             # 막은 Stop의 중복: 판정 없음
        blocked = self.sess()["turn"]
        self.pre(1, steps + 2, twice)
        self.assertEqual(self.stop(1, twice=twice), [{}] * (2 if twice else 1))                     # 다시 막지 않는다
        return blocked

    def scenario_a(self, twice=False):
        """The measured order (turn starts 0/1, 0/4, 0/7, 0/10, every Stop executionNum 0), first turn saved: turns 2–4 block once."""
        steps = self.first_turn(twice)
        got = []
        for _ in range(3):
            got.append(self.blocked_turn_with_reentry(steps, twice))
            steps += 3
        return got, self.sess()

    def test_agy_stop_every_turn_judged(self):                                                     # (a)
        got, s = self.scenario_a()
        self.assertEqual(got, [3, 6, 9])                                                             # 막힌 턴 번호(agy는 Stop과 턴 시작이 하나씩 올린다)
        self.assertEqual((s["turn"], s["in_turn"], s["blocked_turn"], s["agy_stop"]), (11, False, 9, 1))

    def test_agy_stop_measured_order_without_reentry(self):                                        # (a) 보충: 재진입 없이 지시문 순서 그대로
        self.first_turn()
        outs = []
        for steps in (4, 7, 10):
            self.pre(0, steps)
            outs.append(self.stop()[0])
        # 막힌 뒤의 다음 PreInvocation은 재진입으로 본다(2.24.1 규칙 그대로): 셋째 턴은 그 규칙으로 통과, 넷째는 다시 막힘
        self.assertEqual([o.get("decision") for o in outs], [self.BLOCK, None, self.BLOCK])
        self.assertEqual(self.sess()["in_turn"], False)

    def scenario_b(self, twice=False):
        self.first_turn(twice)
        for n, steps in ((2, 4), (3, 7), (4, 10)):
            self.pre(0, steps, twice)
            self.save(n)
            self.assertEqual(self.stop(twice=twice), [{}] * (2 if twice else 1))
            s = self.sess()
            self.assertEqual((s["turn"], s["saved_turn"], s["in_turn"]), (2 * n, 2 * n - 1, False))  # save한 턴 = Stop 전의 턴
        return self.sess()

    def test_agy_stop_saved_turns_pass(self):                                                      # (b)
        s = self.scenario_b()
        self.assertEqual((s["turn"], s["blocked_turn"]), (8, 0))

    def test_agy_stop_duplicate_registration(self):                                                # (c)
        keys = ("turn", "saved_turn", "blocked_turn", "in_turn", "agy_stop", "agy_pre")
        pick = lambda s: {k: s[k] for k in keys}
        once = pick(self.scenario_a()[1])
        self.setUp()
        self.assertEqual(pick(self.scenario_a(twice=True)[1]), once)
        self.setUp()
        once = pick(self.scenario_b())
        self.setUp()
        self.assertEqual(pick(self.scenario_b(twice=True)), once)

    def test_agy_stop_reentry_never_blocks_twice(self):                                            # (d)
        for n, twice in ((1, False), (0, False), (1, True), (0, True)):                             # 실측은 1. 0도 다시 막지 않는다
            self.setUp()
            self.first_turn(twice)
            self.pre(0, 4, twice)
            self.assertEqual(self.stop(twice=twice)[0]["decision"], self.BLOCK)
            self.pre(1, 6, twice)
            self.assertEqual(self.stop(n, twice=twice), [{}] * (2 if twice else 1), (n, twice))   # 재진입의 Stop(1 또는 0)
            s = self.sess()
            self.assertEqual((s["turn"], s["blocked_turn"], s["in_turn"]), (5, 3, False), (n, twice))
            self.pre(0, 9, twice)                                                                    # 다음 사용자 턴은 다시 판정된다
            self.assertEqual(self.stop(twice=twice)[0]["decision"], self.BLOCK, (n, twice))

    def stuck_session(self):
        """The session 2.38.0 (07c1b45) leaves after two turns of the measured order (first turn saved), or None."""
        old = old_core("07c1b45")
        if not old:
            return None
        self.core = old
        self.first_turn()
        self.pre(0, 4)
        self.assertEqual(self.stop(), [{}])                                                          # 2.38.0: 둘째 턴 Stop을 중복으로 버림
        self.core = WL
        return self.sess()

    def test_agy_stop_stuck_old_session_recovers(self):                                            # (e)
        s = self.stuck_session()
        if s is None:
            self.skipTest("git show 07c1b45:core/wl.py 불가")
        self.assertEqual((s["turn"], s["in_turn"], s["agy_stop"], s["agy_pre"]), (3, True, 0, "0/4"))
        self.assertNotIn("size_noted", s)
        self.pre(0, 7)                                                                               # 다음 턴: in_turn이라 턴은 그대로
        self.assertEqual((self.sess()["turn"], self.sess()["agy_stop"]), (3, None))
        out = self.stop()[0]
        self.assertEqual(out["decision"], self.BLOCK)                                                # 판정됨: 턴 3에 save 없음 → 한 번 막힘
        self.assertEqual((self.sess()["in_turn"], self.sess()["blocked_turn"]), (False, 3))
        self.pre(1, 9)
        self.assertEqual(self.stop(1), [{}])                                                         # 재진입: 통과
        self.pre(0, 12)
        self.save(5)
        self.assertEqual(self.stop(), [{}])                                                          # 그다음 턴부터 정상
        self.assertEqual((self.sess()["turn"], self.sess()["saved_turn"]), (7, 6))

    def test_old_cores_miss_the_stop(self):                                                        # (a)(e) 고치기 전 코어에서는 실패한다
        old = old_core("9d43676")
        if not old:
            self.skipTest("git show 9d43676:core/wl.py 불가")
        self.core = old
        self.first_turn()
        outs = []
        for steps in (4, 7, 10):
            self.pre(0, steps)
            outs.append(self.stop()[0])
        self.assertEqual(outs, [{}, {}, {}])                                                         # 9d43676: 하나도 막지 않는다
        self.assertEqual((self.sess()["turn"], self.sess()["in_turn"]), (3, True))                  # 셋째 턴부터 오르지 않는다

    def test_agy_stop_after_cancel_or_error(self):                                                 # (f)
        for reason in ("USER_CANCELED", "ERROR"):
            self.setUp()
            self.first_turn()
            self.pre(0, 4)
            self.assertEqual(self.stop(reason=reason), [{}])                                         # 취소·오류: 막지 않고 세션 그대로
            self.assertEqual((self.sess()["turn"], self.sess()["in_turn"], self.sess()["agy_stop"]), (3, True, None))
            self.pre(0, 7)                                                                           # 다음 턴(같은 턴 번호로 이어짐, 지금과 같다)
            self.assertEqual(self.sess()["turn"], 3)
            self.assertEqual(self.stop()[0]["decision"], self.BLOCK, reason)                       # 그 Stop(0)은 판정된다

    def test_agy_stop_turn_with_tool_calls(self):                                                  # (g)
        self.first_turn()
        for saved, start in ((False, 4), (True, 12)):                                              # 실측처럼 steps는 계속 오른다
            base = self.sess()["turn"]
            for inv, steps in ((0, start), (1, start + 2), (2, start + 4)):
                self.pre(inv, steps)
            self.assertEqual(self.sess()["turn"], base + 1)                                          # 턴은 한 번만
            if saved:
                self.save(base + 1)
            out = self.stop()
            self.assertEqual(out[0].get("decision"), None if saved else self.BLOCK, saved)
            if not saved:
                self.pre(3, start + 7)
                self.assertEqual(self.stop(1), [{}])

    def test_agy_stop_lets_turn_size_note_out_later(self):                                         # (h)
        home = Path(tempfile.mkdtemp())
        conf = home / "config.json"
        conf.write_text(json.dumps({"update": "off"}))
        env = {"WL_HOME": str(home)}
        self.first_turn()
        self.assertEqual(self.ev("turn-start", invocationNum=0, initialNumSteps=4, env=env), [{}])  # 둘째 턴: 문턱 아래
        self.save(2)
        self.assertEqual(self.stop(), [{}])
        self.assertEqual(run(self.root, "show", session="s0")[0], 0)
        r, out = run(self.root, "save", {"type": "REQUEST", "summary": "키움", "quote": "q", "waiting": ["x" * 3000]}, session="s0")
        self.assertEqual(r, 0, out)
        use(self.root, session="f1", tool="agy")
        off = Path(tempfile.mkdtemp())
        (off / "config.json").write_text(json.dumps({"update": "off", "inject_limit": "off"}))
        r, out = self.call("hook", session="f1", env={"WL_HOME": str(off)})
        size = len(json.loads(out)["injectSteps"][0]["systemMessage"]["systemMessage"])
        conf.write_text(json.dumps({"update": "off", "inject_limit": {"agy": {"chars": size + 150, "bytes": None}}}))
        out = self.ev("turn-start", invocationNum=0, initialNumSteps=7, env=env)[0]                 # 셋째 턴: 조건을 만족
        self.assertIn("[Worklog 크기] 주입 ", out["injectSteps"][0]["systemMessage"]["systemMessage"])
        run(self.root, "show", session="c1", tool="agy")                                             # s0의 사건을 읽은 뒤 저장
        self.save(3)
        self.assertEqual(self.stop(), [{}])
        self.assertEqual(self.ev("turn-start", invocationNum=0, initialNumSteps=10, env=env), [{}])  # 넷째 턴: 한 번만
        self.assertEqual(self.sess()["turn"], 7)

    def test_other_tools_stop_and_turn_start_as_before(self):                                      # (i)
        old = old_core("9d43676")
        if not old:
            self.skipTest("git show 9d43676:core/wl.py 불가")
        env = {"WL_HOME": str(TEST_HOME)}
        for tool in ("claude", "codex", "pi"):
            use(self.root, session="k1", tool=tool)
            for cmd, event in (("turn-start", {"prompt_id": "p1"}), ("stop-hook", {"stop_hook_active": False}),
                               ("turn-start", {"prompt_id": "p2"}), ("stop-hook", {"stop_hook_active": True})):
                self.same_as_old(old, tool, "k1", env, cmd=cmd, **event)
                self.call(cmd, tool=tool, session="k1", env=env, **event)                           # 다음 비교의 상태로 진행

    def test_agy_stop_measured_two_registrations(self):                                            # 2026-11-24 실측(AGY-STOP-PROBE-2) 순서
        """Two registrations run one after the other; a Stop the first answers with continue is not sent to the second, and
        agy goes on at once (PreInvocation invocationNum 1, then Stop executionNum 1, continuationActive false)."""
        keys = ("turn", "blocked_turn", "agy_stop", "saved_turn")
        results = []
        for k in (1, 2):
            self.setUp()
            self.ev("hook", k == 2)
            blocks, steps = [], 1
            for n, saved in enumerate((True, False, False, True, False), 1):
                for _ in range(k):
                    self.pre(0, steps)
                if n == 1:
                    use(self.root, session="c1", tool="agy")
                if saved:
                    self.save(n)
                first = self.stop()[0]                                                               # 앞 등록
                blocked = first.get("decision") == self.BLOCK
                if not blocked and k == 2:
                    self.assertEqual(self.stop(), [{}])                                              # 통과한 Stop은 뒤 등록에도 온다
                if blocked:                                                                          # 막은 Stop은 뒤 등록에 오지 않는다
                    for _ in range(k):
                        self.pre(1, steps + 3)
                    self.assertEqual(self.stop(1, twice=k == 2), [{}] * k)
                blocks.append(int(blocked))
                steps += 6
            s = self.sess()
            results.append((blocks, {x: s[x] for x in keys}))
        self.assertEqual(results[0][0], [0, 1, 1, 0, 1])
        self.assertEqual(results[1], results[0])                                                     # 등록 2개 = 등록 1개

    # --- 2.39.0 r3: 늦게 온 중복 Stop과 실측하지 않은 변형 ---
    def blocked(self, out):
        return out[0].get("decision") == self.BLOCK

    def user_turn_late_dup(self, steps, rerun_inv=1, rerun_n=1):
        """A user turn without save: S0 blocks; agy re-runs (PreInvocation rerun_inv); the blocked S0 is delivered again late
        (after that PreInvocation); then the re-run's own Stop (rerun_n). Returns how many of the three Stops blocked."""
        self.pre(0, steps)
        n = int(self.blocked(self.stop()))
        self.pre(rerun_inv, steps + 2)
        n += int(self.blocked(self.stop(0)))                                                         # 늦은 중복 S0
        n += int(self.blocked(self.stop(rerun_n)))                                                   # 다시 돈 턴의 진짜 Stop
        return n

    def test_agy_late_duplicate_stop_blocks_once(self):                                            # 필수 2: 늦은 중복 한 번
        self.first_turn()
        self.assertEqual(self.user_turn_late_dup(4), 1)
        s = self.sess()
        self.assertEqual((s["turn"], s["blocked_turn"], s["in_turn"]), (6, 3, False))               # 늦은 중복도 S1도 보호 단계(agy_hold)로 통과
        self.pre(0, 9)                                                                               # 다음 사용자 턴: 정상 판정
        self.assertTrue(self.blocked(self.stop()))

    def test_agy_late_duplicate_every_block_once_per_user_turn(self):                              # 필수 2: 지연이 막을 때마다 되풀이
        self.first_turn()
        self.assertEqual([self.user_turn_late_dup(steps) for steps in (4, 9, 14, 19)], [1, 1, 1, 1])

    def test_agy_variant_rerun_stop_zero(self):                                                    # (가) 다시 돈 뒤의 Stop이 0: 문제 없음
        self.first_turn()
        self.pre(0, 4)
        self.assertTrue(self.blocked(self.stop()))
        self.pre(1, 6)
        self.assertEqual(self.stop(0), [{}])                                                         # 새 Stop으로 판정되어 보호로 통과
        self.assertEqual((self.sess()["turn"], self.sess()["in_turn"]), (5, False))
        self.pre(0, 9)
        self.assertTrue(self.blocked(self.stop()))                                                   # 다음 사용자 턴은 정상 판정

    def test_agy_variant_passed_dup_after_next_turn(self):                                         # (나) 통과한 Stop의 중복이 다음 턴 시작 뒤
        self.first_turn()                                                                            # 턴 1 통과(S0)
        self.pre(0, 4)
        out = self.stop()                                                                            # 통과한 S0의 늦은 중복(다음 턴 시작 뒤)
        self.assertTrue(self.blocked(out))                                                           # 최악: 작업 전에 한 번 막힘(끝난 Stop에 대한 답)
        self.assertEqual(self.stop(), [{}])                                                          # 이 턴의 진짜 S0은 중복으로 버려진다
        self.pre(0, 7)
        self.assertEqual(self.stop(), [{}])                                                          # 막힌 뒤로 보아 통과: 확인이 빠짐
        self.pre(0, 10)
        self.assertTrue(self.blocked(self.stop()))                                                   # 그 뒤 정상
        self.pre(1, 12)                                                                              # agy가 다시 돎
        self.assertEqual(self.stop(1), [{}])
        self.pre(0, 15)
        self.assertTrue(self.blocked(self.stop()))                                                   # 계속 정상

    def test_agy_variant_rerun_invocation_zero(self):                                              # (다) 다시 도는 PreInvocation이 0
        self.first_turn()
        self.assertEqual(self.user_turn_late_dup(4, rerun_inv=0), 1)                                 # 늦은 중복이 판정돼 통과해도 S1은 보호 단계로 통과
        self.pre(0, 9)
        self.assertTrue(self.blocked(self.stop()))
        self.setUp()
        self.first_turn()
        self.assertEqual([self.user_turn_late_dup(s, rerun_inv=0) for s in (4, 9, 14)], [1, 1, 1])  # 되풀이돼도 사용자 턴마다 한 번
        self.setUp()
        self.first_turn()
        self.pre(0, 4)
        self.assertTrue(self.blocked(self.stop()))
        self.pre(0, 6)                                                                               # 늦은 중복 없이 0으로 다시 돎
        self.assertEqual(self.stop(1), [{}])

    def test_agy_variant_rerun_with_tool_calls(self):                                              # (라) 다시 돈 턴에 도구 호출 여러 번
        self.first_turn()
        self.pre(0, 4)
        self.assertTrue(self.blocked(self.stop()))
        for inv, steps in ((1, 6), (2, 8), (3, 10)):
            self.pre(inv, steps)
        self.assertEqual(self.stop(0), [{}])                                                         # 늦은 중복: 보호로 통과
        self.assertEqual(self.stop(1), [{}])                                                         # 보호 단계로 통과
        self.assertEqual((self.sess()["turn"], self.sess()["in_turn"]), (6, False))

    def test_agy_any_delivery_order_never_loops(self):                                             # 무한 반복 없음: 변형 조합 전체
        """agy re-runs only while the Stop it waits for answers continue. For every combination of the re-run's invocationNum
        (0 or 1), a late copy of each blocked Stop (or none, its answer counted too), the re-run's PreInvocation delivered once
        or twice and the re-run Stop's number (0, 1 or rising): the message is blocked exactly once (up to 9 re-runs) and the
        next user message is judged (blocked again without save)."""
        import itertools
        for rerun_inv, late, twice, rerun_n in itertools.product((0, 1), (False, True), (False, True), ("0", "1", "rising")):
            case = (rerun_inv, late, twice, rerun_n)
            self.setUp()
            steps = self.first_turn() + 3
            self.pre(0, steps - 3)
            first = self.blocked(self.stop())
            self.assertTrue(first, case)                                                             # 첫 막힘이 실제로 일어난다
            blocks, waited = 1, True
            for k in range(1, 10):
                if not waited:                                                                       # 기다린 Stop이 통과: agy가 멈춘다
                    break
                self.pre(rerun_inv, steps, twice)
                steps += 2
                if late:
                    blocks += int(self.blocked(self.stop(0)))                                        # 늦은 사본의 답도 센다
                n = {"0": 0, "1": 1, "rising": k}[rerun_n]
                waited = self.blocked(self.stop(n))
                blocks += int(waited)
            self.assertEqual(blocks, 1, case)
            self.pre(0, steps + 1)
            self.assertTrue(self.blocked(self.stop()), case)                                        # 다음 메시지는 판정된다

    def test_agy_interleaved_late_copies_block_once(self):                                         # 재확인 반례: A·B가 엇갈린 순서
        """Two registrations A and B, no save: Stop 0 (A) blocks → re-run PreInvocation 1 (A) → the blocked Stop 0 late at B →
        the same PreInvocation late at B (a key already seen) → the re-run's Stop 1 (A). Before 2.39.0's hold the late copies
        inflated the turn counter and Stop 1 was blocked again (seven blocks in six rounds). Now each message is blocked once."""
        steps = self.first_turn()
        for _ in range(4):
            self.pre(0, steps, twice=True)
            self.assertTrue(self.blocked(self.stop()))                                              # A가 막음(B에는 오지 않음)
            self.pre(1, steps + 2)                                                                   # A
            self.assertEqual(self.stop(0), [{}])                                                     # 늦은 S0 (B)
            self.pre(1, steps + 2)                                                                   # 늦은 P1 (B): 이미 본 키
            self.assertEqual(self.stop(1), [{}])                                                     # 다시 돈 Stop (A): 다시 막지 않음
            self.assertEqual(self.stop(1), [{}])                                                     # 그 사본 (B)
            steps += 5

    def test_agy_late_first_preinvocation_after_block(self):                                       # 번호 0 PreInvocation의 늦은 사본
        steps = self.first_turn()
        self.pre(0, steps)                                                                           # A
        self.assertTrue(self.blocked(self.stop()))
        turn = self.sess()["turn"]
        self.pre(0, steps)                                                                           # B로 늦게: 보호를 풀지 않는다
        self.assertEqual((self.sess()["turn"], self.sess()["agy_hold"]), (turn, "blocked"))
        self.pre(1, steps + 2)
        self.assertEqual(self.stop(1), [{}])
        self.pre(1, steps + 2)                                                                       # 다시 돈 키와 첫 키의 늦은 사본
        self.pre(0, steps)
        self.assertEqual(self.sess()["agy_hold"], "passed")
        self.pre(0, steps + 5)                                                                       # 다음 사용자 메시지
        self.assertEqual(self.sess()["agy_hold"], "clear")
        self.assertTrue(self.blocked(self.stop()))

    def test_agy_stop_without_rerun_then_new_message(self):                                        # 권고의 순서: 받아들인 확인 빠짐
        """Stop 0 blocks, then a Stop 1 passes with no PreInvocation between, then a PreInvocation 0 and its Stop. The
        PreInvocation cannot be told from a re-run numbered 0, so that Stop passes (9d43676 blocked it: one check fewer); the
        message after is judged. Clearing the hold there would block a re-run numbered 0 twice."""
        steps = self.first_turn()
        self.pre(0, steps)
        self.assertTrue(self.blocked(self.stop()))
        self.assertEqual(self.stop(1), [{}])
        self.assertEqual(self.sess()["agy_hold"], "blocked")
        self.pre(0, steps + 2)
        self.assertEqual(self.stop(), [{}])
        self.pre(0, steps + 5)
        self.assertTrue(self.blocked(self.stop()))

    def test_agy_hold_from_old_core_mid_block(self):                                               # 옛 코어가 막은 메시지를 이어받음
        """An earlier core blocked the message (its session file has no agy_hold); this core takes over right after the block,
        after the re-run's PreInvocation or after a late copy of the blocked Stop. Registrations A and B, as measured numbers
        except the blocked Stop (5, so that the earlier cores' stale-number defect does not hide the block): the re-run
        PreInvocation 1 (A·B), the blocked Stop late at B, the re-run's Stop 1 (A) passes; the next message without save is
        blocked once. Before agy_hold_of the file got only the 2.24.0 rule and Stop 1 was blocked a second time."""
        for tag in ("9d43676", "07c1b45"):
            old = old_core(tag)
            if not old:
                self.skipTest(f"git show {tag}:core/wl.py 불가")
            for switch in ("block", "rerun", "late", "back"):                                       # back: 새 → 옛(다시 씀) → 새
                case = (tag, switch)
                self.setUp()
                self.core = WL if switch == "back" else old
                steps = self.first_turn()
                self.pre(0, steps, twice=True)
                self.assertTrue(self.blocked(self.stop(5)), case)
                self.core = {"block": WL, "back": old}.get(switch, old)
                self.pre(1, steps + 2, twice=True)
                if self.core == old:
                    self.assertNotIn("agy_hold", self.sess(), case)                                  # 옛 코어는 이 키를 모른다(다시 쓰면 빠짐)
                self.core = WL if switch in ("rerun", "back") else self.core
                self.assertEqual(self.stop(5), [{}], case)                                           # 막은 Stop의 늦은 사본 (B)
                self.core = WL
                self.assertEqual(self.stop(1), [{}], case)                                           # 다시 돈 Stop (A): 다시 막지 않음
                self.pre(0, steps + 5, twice=True)
                self.assertTrue(self.blocked(self.stop()), case)                                    # 다음 메시지는 한 번 막힘
                self.pre(1, steps + 7)
                self.assertEqual(self.stop(1), [{}], case)
                self.assertEqual(self.sess()["agy_hold"], "passed", case)

    def test_agy_hold_from_old_core_two_turns_in_turn(self):                                       # 재확인 4의 반례: 막은 턴 + 2, 턴 안
        """Registrations A and B, measured numbers, no save, the earlier core first. Message 1: S0 blocks, the re-run's S1
        passes and its copy at B comes two events late. Message 2: P0's copy at B comes one event late; S0 (A) blocks, then the
        two late copies arrive (turn = blocked_turn + 2, in a turn). This core takes over at the re-run PreInvocation: the
        re-run's Stop passes and message 3 is blocked once (before agy_hold_of read that state as "rerun": blocked twice)."""
        for tag in ("9d43676", "07c1b45"):
            old = old_core(tag)
            if not old:
                self.skipTest(f"git show {tag}:core/wl.py 불가")
            self.setUp()
            self.core = old
            got = []
            self.ev("hook", twice=True)
            self.pre(0, 1, twice=True)                                                               # 메시지 1
            got.append(self.stop(twice=True))
            self.pre(1, 3, twice=True)
            got.append(self.stop(1))                                                                 # A. B 사본은 두 이벤트 늦게
            self.pre(0, 5)                                                                           # 메시지 2, A. B 사본은 한 이벤트 늦게
            got.append(self.stop(twice=True))
            got.append(self.stop(1))                                                                 # 메시지 1 S1의 늦은 사본
            self.pre(0, 5)                                                                           # P0의 늦은 사본
            s = self.sess()
            self.assertEqual((s["turn"] - s["blocked_turn"], s["in_turn"]), (2, True), tag)
            self.core = WL                                                                           # 여기서 바꾼다
            self.pre(1, 7, twice=True)
            got.append(self.stop(1, twice=True))                                                     # 다시 돈 진짜 Stop: 통과해야 한다
            self.pre(0, 9, twice=True)                                                               # 메시지 3
            got.append(self.stop(twice=True))
            self.pre(1, 11, twice=True)
            got.append(self.stop(1, twice=True))
            flat = [int(self.blocked([o])) if o else 0 for out in got for o in out]
            self.assertEqual(flat, [1, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0], tag)

    def test_agy_switch_core_between_messages(self):                                               # 보통의 업데이트: 메시지 사이에 바꿈
        for tag in ("9d43676", "07c1b45"):
            old = old_core(tag)
            if not old:
                self.skipTest(f"git show {tag}:core/wl.py 불가")
            for ended in ("saved", "blocked"):
                case = (tag, ended)
                self.setUp()
                self.core = old
                steps = self.first_turn()
                if ended == "blocked":                                                               # 옛 코어가 막고 다시 돈 Stop이 통과
                    self.pre(0, steps)
                    self.assertTrue(self.blocked(self.stop(5)), case)
                    self.pre(1, steps + 2)
                    self.assertEqual(self.stop(6), [{}], case)
                    steps += 5
                self.core = WL
                held = self.sess().get("agy_hold")
                self.pre(0, steps)
                self.assertTrue(self.blocked(self.stop()), case)                                    # 새 코어의 첫 메시지: 한 번 막힘
                self.pre(1, steps + 2)
                self.assertEqual(self.stop(1), [{}], case)
                self.pre(0, steps + 5)
                self.assertTrue(self.blocked(self.stop()), case)                                    # 그다음도 판정
                self.assertIsNone(held, case)

    @unittest.skipUnless(os.environ.get("WL_AGY_ORDER"), "WL_AGY_ORDER=1일 때만(전수 열거, 지연 1개 약 2분)")
    def test_agy_order_model_enumeration(self):
        r = subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("agy_order_model.py")), "--delays",
                            os.environ.get("WL_AGY_ORDER_DELAYS", "1")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_agy_invocation_num_never_restarts(self):                                              # (바) 실측(0으로 돌아감)과 다른 가정: 막힘 1번 뒤 0이 올 때까지 통과
        self.ev("hook")
        self.pre(0, 1)
        use(self.root, session="c1", tool="agy")
        self.save(1)
        self.assertEqual(self.stop(), [{}])
        self.pre(1, 4)                                                                               # 메시지 2: 1 → (막힘) → 2
        self.assertTrue(self.blocked(self.stop()))
        self.pre(2, 6)
        self.assertEqual(self.stop(1), [{}])
        self.pre(3, 9)                                                                               # 메시지 3: 3, save 함
        self.save(3)
        self.assertEqual(self.stop(), [{}])
        self.pre(4, 12)                                                                              # 메시지 4: 4, save 안 함
        self.assertEqual(self.stop(), [{}])                                                          # 받아들인 한계: 0이 오지 않아
        self.pre(5, 14)                                                                              # 막힘 뒤의 보호가 풀리지 않는다
        self.assertEqual(self.stop(), [{}])                                                          # (확인이 빠지는 쪽, 반복 없음)
        self.pre(0, 17)                                                                              # 0이 오면 다시 판정
        self.assertTrue(self.blocked(self.stop()))
        self.setUp()
        s = self.stuck_session()                                                                     # 굳은 옛 세션에서 시작해도
        if s is None:
            self.skipTest("git show 07c1b45:core/wl.py 불가")
        self.pre(5, 7)
        self.assertTrue(self.blocked(self.stop()))                                                   # 그 Stop(0)은 판정된다
        self.pre(6, 9)
        self.assertEqual(self.stop(1), [{}])

    def flows_after_block(self, flow, rising):
        """Blocks of the next two user messages (no save) after one blocked message and `flow`: "no-rerun" (the host does
        not re-run), "rerun-cancel" (re-run, then a cancelled Stop), "rerun-save" (re-run that saves). Stop numbers as
        measured (0 per message, 1 for the re-run), or rising through the conversation so that 9d43676 is not tripped by its
        old defect."""
        self.first_turn()
        num = iter(range(10, 100)) if rising else None
        n = lambda k: next(num) if rising else k
        self.pre(0, 4)
        self.assertTrue(self.blocked(self.stop(n(0))))
        if flow != "no-rerun":
            self.pre(1, 6)
            if flow == "rerun-save":
                self.save(30)
            out = self.stop(n(1), reason="USER_CANCELED" if flow == "rerun-cancel" else "NO_TOOL_CALL")
            self.assertEqual(out, [{}])
        got = []
        for steps in (9, 12):
            self.pre(0, steps)
            got.append(int(self.blocked(self.stop(n(0)))))
        return got

    def test_agy_hold_loses_no_check_vs_9d43676(self):                                             # 보호 때문에 새로 빠지는 확인이 없다
        old = old_core("9d43676")
        want = {"no-rerun": [0, 1], "rerun-cancel": [0, 1], "rerun-save": [1, 0]}                    # 막은 뒤 다시 돌지 않거나 취소되면
        for flow in want:                                                                            # 다음 메시지는 2.24.0부터 통과했다
            got = []
            for core, rising in ((WL, False), (WL, True), *(((old, True),) if old else ())):
                self.setUp()
                self.core = core
                got.append(self.flows_after_block(flow, rising))
            self.assertEqual(got, [want[flow]] * len(got), flow)
