#!/usr/bin/env python3
"""Worklog shared core (format 2): several works per project, one append-only event log per work.

Commands:  works | use | new-work | show | save | skip | close | verify | archive | reopen | reassign | rename | find | off | on | version
           | update | help
           | hook | turn-start | stop-hook
Storage:   <root>/.worklog/{index.json, project.md?, works/<id>/{events.jsonl, state.json, state.md, writer.json},
           sessions/<tool>_<session>.json, install.json?, .lock, off?}   (off = 이 프로젝트의 Worklog가 꺼짐. 원장 아님)
Connected: a folder whose .worklog/ exists (WL_HOME, ~/.worklog, only with index.json). The first new-work creates it
           (user-level install, 2.21.0) and the installer's --root mode creates it too; the hooks say NOT_CONNECTED elsewhere.
Root:      --root as given (hooks too); without it, commands use candidate_root(cwd) and hooks candidate_root(event cwd)
           (2.25.0): cwd when it is connected, else the nearest
           folder with .worklog/index.json up to the git top level, else the git top level, else (not git) cwd.
Standard library only. Never runs business commands.
"""
import argparse, datetime, fcntl, fnmatch, hashlib, json, os, re, shlex, subprocess, sys, time, uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path

FORMAT = "worklog/2"
VERSION = "2.39.0"  # 코어·규칙 버전(CHANGELOG.md와 같아야 한다). FORMAT은 원장 구조 전용
TYPES = ["REQUEST", "APPROVAL", "D_USER", "D_AGENT", "ASSUMPTION", "RESULT", "VERIFICATION",
         "BLOCKER", "CORRECTION", "CHECKPOINT", "HANDOFF", "CHANGE", "Q",
         "WRITER_ACQUIRED", "WRITER_RELEASED"]
USER_TYPES = {"REQUEST", "APPROVAL", "D_USER"}
REMOVE_TYPES = {"D_USER", "APPROVAL", "CORRECTION"}
STATUSES = ["ACTIVE", "PAUSED", "BLOCKED", "COMPLETED", "CANCELLED"]
# Per-tool differences in one table (2.26.1). Order = the session-variable lookup order of identity(). A tool not listed (or
# none) behaves like claude: hook_tool(). Values only; the judgements (agy's turn count, Stop dedup) stay in the hook functions.
#   env            session id variable (pi: set by the Worklog extension, 2.24.0)
#   marks          duplicate-delivery marks: "hook_keys" (claude·codex·pi: SessionStart/UserPromptSubmit/Stop keys, 2.25.0) or
#                  "agy" (agy_pre/agy_stop, a turn started by the first PreInvocation, a second SessionStart before any turn, 2.24.2)
#   inject         SessionStart output: "additionalContext" (hookSpecificOutput) or "injectSteps" (agy hooks.json, 2.24.0)
#   stop_decision  the Stop hook's "decision" when it blocks
#   empty_reply    what a hook prints when it has nothing to say (agy's hooks.json wants a JSON object; the others print nothing)
#   cancel_reasons Stop terminationReason values that are never blocked (agy)
#   hook_warning   whether a session file with no hook record gets HOOK_WARNING (pi: hooks only with the user-level extension)
#   resume_inject  whether a resumed conversation gets SessionStart again (2.39.0). agy calls it once, when a new conversation
#                  starts (`--conversation <id>` resumes without it), so its turn-start hook carries the size line instead
# The hook payload keys (cwd or agy's workspacePaths[0], session_id or agy's conversationId) are read the same way for every tool.
HOOK_TOOLS = {
    "codex": {"env": "CODEX_THREAD_ID", "marks": "hook_keys", "inject": "additionalContext", "stop_decision": "block",
              "empty_reply": None, "cancel_reasons": (), "hook_warning": True, "resume_inject": True},
    "claude": {"env": "CLAUDE_CODE_SESSION_ID", "marks": "hook_keys", "inject": "additionalContext", "stop_decision": "block",
               "empty_reply": None, "cancel_reasons": (), "hook_warning": True, "resume_inject": True},
    "agy": {"env": "ANTIGRAVITY_CONVERSATION_ID", "marks": "agy", "inject": "injectSteps", "stop_decision": "continue",
            "empty_reply": "{}", "cancel_reasons": ("USER_CANCELED", "ERROR"), "hook_warning": True,
            "resume_inject": False},
    "pi": {"env": "PI_SESSION_ID", "marks": "hook_keys", "inject": "additionalContext", "stop_decision": "block",
           "empty_reply": None, "cancel_reasons": (), "hook_warning": False, "resume_inject": True},
}
TOOL_ENV = [(name, t["env"]) for name, t in HOOK_TOOLS.items()]
WORK_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
ID_MAX = 40
PROJECT_MAX = 4000
LIST_MAX = 10
DONE_MAX = 3      # SessionStart 목록 뒤에 보여 주는 최근 COMPLETED 작업 수
UNSEEN_MAX = 20   # show·use·주입의 "못 본 사건" 절에 보이는 최대 사건 수(2.23.0, 가정값)
UNSEEN_SUMMARY_MAX = 80  # 그 절의 summary 표시 글자 상한(2.23.0부터 80. U28 B9의 "200자 상한"보다 좁아 그대로 둔다). 전문은 show --json
ART_MAX = 15      # state.md: 산출물이 이보다 많으면 폴더별 요약
RECENT_ARTS = 10  # 2.38.0 (U41, 사용자 결정): 열린 산출물이 ART_MAX를 넘을 때 주입·show가 [최근]으로 보이는 산출물 수
# 2.30.0 (U28 B5): SessionStart 주입 상한(훅 출력 하나마다). chars = 글자, bytes = UTF-8 바이트, None = 검사 안 함.
# 2.32.0 (2026-10-30 사용자 결정, 도구 간 통일성·결과 안정성): 네 도구 모두 Claude 기준 10,000자. Claude Code는 훅 출력마다 10,000자
# 고정(설정으로 못 올림). Codex는 기본 약 2,500토큰(≈10,000B)이라 설치기가 SessionStart 훅에 additionalContextLimit 10000을 써서
# 10,000자(UTF-8 최대 4B/자 → 40,000B ≈ 10,000토큰)를 받친다. agy는 약 49,000자 관측값을, pi는 상한 없음을 10,000자에 맞췄다.
# WL_HOME/config.json "inject_limit"로 도구별 재정의·끄기
INJECT_LIMITS = {"claude": {"chars": 10000, "bytes": None}, "codex": {"chars": 10000, "bytes": None},
                 "agy": {"chars": 10000, "bytes": None}, "pi": {"chars": 10000, "bytes": None}}
KEEP_OPEN = 20    # 상한을 넘을 때 주입에 남기는 최근 열린 결정 수(Map: 결정은 따로 보호). show 출력 기준(2.37.0)도 같다
# 2.37.0 (U36): use·show 상태 출력 기준(출력 하나마다, 호출의 도구 판정 --tool → WL_TOOL → 도구 세션 환경변수로 고른다). Codex 모델은 셸 명령마다 출력 상한(max_output_tokens)을
# 스스로 골라(관찰 450~12,000) 넘치면 머리와 꼬리만 남기고 가운데를 자른다. 기준을 넘으면 산출물 절 → 오래된 열린 결정
# 순으로 접고(2.38.0 U39: 닫힌 묶음 절은 기준과 상관없이 늘 CLOSED_FOLDED 두 줄이라 접는 단계에서 빠졌다) show --folded로 접힌 부분만 보인다. codex만 16,000B, 나머지는 기준 없음(전과 같은 출력). WL_HOME/config.json "show_limit"
SHOW_LIMITS = {"claude": {"chars": None, "bytes": None}, "codex": {"chars": None, "bytes": 16000},
               "agy": {"chars": None, "bytes": None}, "pi": {"chars": None, "bytes": None}}
CODEX_SHOW_LINE = "use·show는 출력 상한(max_output_tokens)을 지정하지 않고 실행한다."  # 2.37.0 (U36 D2): Codex SessionStart 주입 머리
ALIAS_MAX = 2     # 주입의 경로 별칭 수(②⑧, D142)
NEW_WORK_PREFIX = re.compile(r"^\s*새\s*작업\s*[:：]\s*")
WORKTREE_WARNING = ("git worktree 안입니다. 여기서 저장한 기록은 본 저장소와 갈라져 병합 때 .worklog/works/*/events.jsonl이 충돌합니다. "
                    "기록은 본 저장소 세션에서 하고, 여기서 저장했다면 병합 전에 충돌을 사람이 정리하세요.")
HOOK_WARNING = ("Hook 미작동 의심: 세션 파일에 Hook 기록이 없습니다(꺼짐·미신뢰·세션 ID 불일치 가능). "
                "Codex는 /hooks에서 신뢰, Claude Code는 .claude/settings.local.json을 확인하고 사용자에게 보고하세요.")
STARTED = time.time()  # this process's start: a Stop hook that began before the previous Stop of its session finished is a duplicate (2.25.0)
SESSIONSTART_DUP = 5  # seconds: the same SessionStart source again within this is a duplicate registration (2.25.0)
NO_WORK_GUIDE = ("사용자에게 작업을 지정받을 때까지 저장하지 않는다. 지정이 없으면 한 번 묻고 skip으로 마친다. "
                 "작업이 하나뿐이고 \"이어서\"면 그 작업을 use한다.")
EMPTY_GUIDE = ("기존 작업이 없다. 첫 기록 대상 요청에서 묻지 않고 new-work로 새 작업을 만들고 그 턴에 save한다"
               "(제목은 사용자가 주면 그대로, 없으면 요청에서 정한다).")  # 2.25.0, auto=on. auto=off: NO_WORK_GUIDE
NOT_CONNECTED_HEAD = "Worklog에 연결되지 않은 폴더입니다({root}에 .worklog 없음)."  # show's first line (2.26.0); the line after it is not_connected_line()
NOT_CONNECTED = (NOT_CONNECTED_HEAD + " 사용자가 `새 작업: <제목>`이라 하면 "
                 "`new-work \"<제목>\" --quote \"<원문>\"`이 이 폴더를 연결합니다. 그 전에는 Worklog 절차(작업 지정 질문·save·skip)를 적용하지 않습니다.")
FIRST_CONNECT_NOTICE = "첫 연결 턴: Hook 세션 파일이 없어 hooks는 null(다음 턴부터 true/false)."  # 2.26.0 (D48)

SAVE_HELP = """save: 턴마다 한 번, stdin으로 JSON 하나를 넣는다.  예) python3 -B wl.py save <<'EOF' ... EOF
{
  "work": "habit-plan",                    # 선택. 생략하면 이 세션의 현재 작업(use/new-work로 정함)
  "type": "REQUEST",                       # REQUEST APPROVAL D_USER D_AGENT ASSUMPTION RESULT VERIFICATION BLOCKER CORRECTION CHECKPOINT HANDOFF CHANGE Q
  "summary": "이번 턴에 일어난 일 한두 문장",
  "quote": "사용자 원문 일부(그대로)",      # REQUEST/APPROVAL/D_USER, 목표 설정, 사용자 제약 해제에 필수
  "goal": "최초 목표",                     # 처음 한 번만. 생략하면 첫 save가 작업 제목을 목표로 쓴다. 이후 값 변경은 decisions(replaces)로
  "decisions": [{"text": "11분으로 변경(집중 유지)", "replaces": "D1"},
                {"text": "3·5·3분 배분(모델 제안)", "source": "model"}],
  "constraints": ["다른 프로젝트 자료 조회 금지(사용자 변경 전까지)"],
  "constraints_remove": {"C2": "해제 근거"},   # [U] 제약: type D_USER/APPROVAL/CORRECTION + quote. [M] 제약: 사유만으로 해제. 같은 제약 재입력은 자동 무시
  "waiting": ["note-guide.md는 다음 요청까지 작성 보류", "확인 필요: 2화는 원작 282행부터라고 가정(원작 목차로 확인)", "확인 필요: 운영 DB에서 같은 결과(사용자가 접근 권한을 주면 실행)"],  # 전체 교체. 생략하면 유지, []면 비움. 확인 안 된 가정·결과와 사용자 사정으로 못 한 확인도 constraints·next_action이 아니라 여기에 '확인 필요: <무엇>(무엇으로 확인되는지)'로. COMPLETED·HANDOFF 뒤 수용한 항목만 빼고 나머지는 다시 적는다
  "next_action": "다음 행동",
  "status": "ACTIVE",                      # ACTIVE PAUSED BLOCKED COMPLETED CANCELLED. 사용자가 작업이 끝났다고 말하기 전까지 COMPLETED로 바꾸지 않는다
  "artifacts": [{"path": "note-guide.md"}],
  "artifacts_moved": {"note-guide.md": "docs/note-guide.md"},  # 기록한 산출물 파일을 옮겼을 때 옛 경로 → 새 경로(새 경로 파일이 있어야 한다)
  "artifacts_gone": [{"path": "draft.md", "reason": "사용자가 지웠다고 확인"}],  # 기록한 산출물을 영구히 지웠을 때(사용자 확인 뒤). 누락 보고·verify missing에서 빠진다
  "tasks": [{"id": "T1", "text": "초안 작성", "done_when": "3장까지 씀"}, {"id": "T2", "text": "검토 반영", "after": ["T1"]}],  # 할 일. 새 번호는 다음 번호(최대+1, 적힌 순서대로), 있는 번호는 준 키만 갱신. status open done cancelled deferred(생략 시 open). after는 같은 작업의 번호만([]면 비움). check 대상 아님
  "check": {"D1": "'저녁 식사 후 11분'", "C1": "미반영: 알림은 만들지 않았고 본문에 넣을 내용이 아님"}
                                           # 텍스트 산출물이 있으면 모든 유효 결정·제약 ID 필수(close로 닫은 결정은 빠진다). 값은 둘 중 하나:
                                           # ① 규칙이 지켜졌음을 보여 주는 산출물 본문 구절(4자 이상)을 따옴표로 인용(본문에서 대조, 공백 무시)
                                           # ② "미반영: <이유>" — 작업 방식 제약이나 그림·압축 파일처럼 인용할 수 없는 것. 정상이며 결과의 unreflected에 표시
}
필드는 필요한 것만 넣는다.
"직전 사건과 같은 세션·같은 summary" 거부는 되감기(rewind) 뒤 재저장일 수 있다: show로 확인하고 이미 저장됐으면 skip, 새 내용이면 summary를 바꾼다.
결과의 artifacts_missing(또는 show의 "[Worklog 산출물 없음]"): 이 세션이 기록한 산출물이 실제 파일에 없다(되감기 코드 복원·이동·삭제). 같은 세션에는 한 번만 보인다.
결과의 closed_topics: 결정을 더한 save에서 닫힌 묶음이 있을 때만 나온다. hint를 따른다.
결과의 결정·대기는 이번 save가 바꾼 것만 나온다: decisions_changed(더한 결정), waiting_added·waiting_dropped(대기 증감), open_decisions·waiting_count(개수). 전체 상태는 show.
결과의 waiting_dropped: 이번 save로 빠진 대기다. 의도한 것이 아니면 사용자에게 알리고 다음 save의 waiting에 다시 넣는다.
명령: works(JSON 목록) · use <id> --quote · new-work "<제목>" --quote [--root <root>] [--force](id는 제목의 영문·숫자 슬러그, 한글만·숫자만이면 work·work-2) · show [--work <id>](현재 작업이 없으면 목록) · save · skip "이유"(원장에 쓰지 않음) · verify [--work <id> | --all] · archive/reopen <id>(COMPLETED/ACTIVE로) · close(stdin JSON {"ids": "D54-D65, D67", "label": "2.27.0", "note": "주요 주제 두세 개", "artifacts": [".review/*"]}, 대체된 결정은 자동 제외) · reopen --closed <label> · show --closed [<label> | --all] · find · reassign <잘못된 id> (<맞는 id> | --new "<제목>") --events E0003-E0005 --quote · rename <id> "<새 제목>" --quote · off --quote [--reason] · on"""
QUOTE = re.compile(r"'(.+?)'|\"(.+?)\"|‘(.+?)’|“(.+?)”", re.DOTALL)
MIN_QUOTE = 4


class Reject(Exception):
    pass


class ToolAmbiguous(Reject):
    """2.27.0 (U16, N-1): two or more tool session variables and no --tool/WL_TOOL. Refused by every command that reads the
    session, including the ones that otherwise run without a session (show·works·verify·off)."""


def norm(text):
    return " ".join(str(text).split())


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def parse_version(v):
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return None


def json_dict(path):
    """A JSON object file as a dict; {} when the file is missing, unreadable, not JSON or not an object."""
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def store(root):
    return Path(root).resolve() / ".worklog"


def is_wl_home(d):
    """d (a .worklog store) is the user's WL_HOME (~/.worklog: config, registry, user-level manifest)."""
    return Path(d).resolve() == WL_HOME.resolve()


def connected(d):
    """The store d is a connection: a directory that is not just WL_HOME (it counts only when it also holds works, i.e. the
    home folder itself is a Worklog project). Every "is this folder connected" check of the commands and hooks uses this."""
    return d.is_dir() and (not is_wl_home(d) or (d / "index.json").is_file())


def connected_here(p):
    """p/.worklog is a connection (see connected)."""
    return connected(p / ".worklog")


def has_works(p):
    """p/.worklog/index.json exists and p/.worklog is not WL_HOME (the upward search never joins the home folder's store)."""
    d = p / ".worklog"
    return (d / "index.json").is_file() and d.resolve() != WL_HOME.resolve()


def git_top(cwd):
    """The nearest folder at or above cwd with a .git entry (directory, or file in a worktree), or None."""
    for p in (cwd, *cwd.parents):
        if os.path.lexists(p / ".git"):
            return p
    return None


def root_info(cwd):
    """candidate_root (2.25.0) with its reasons: {root, cwd, git (top level or None), outside (a folder above the git top
    level whose Worklog records were not joined, or None)}. Rules (PLAN-auto-connect §6-2): cwd when it is connected
    (2.21.0 behaviour); inside git, the nearest folder up to the git top level with .worklog/index.json, else the git top
    level (no new store in a subfolder); not git: cwd (no upward search, so ~ or a temp folder above is never joined)."""
    cwd = Path(cwd).resolve()
    top = git_top(cwd)
    info = {"cwd": cwd, "git": top, "outside": None, "root": cwd}
    if connected_here(cwd) or top is None:
        return info
    path = (cwd, *cwd.parents)
    inside = path[1:path.index(top) + 1]
    info["root"] = next((p for p in inside if has_works(p)), top)
    info["outside"] = next((p for p in path[path.index(top) + 1:] if has_works(p)), None)
    return info


def candidate_root(cwd):
    return root_info(cwd)["root"]


def identity_how(args):
    """(tool, session id, how the tool was decided: "--tool 지정", "WL_TOOL" or "환경변수 <NAME>에서 추정"). 2.27.0 (U16): without
    --tool and WL_TOOL, two or more tool session variables at once (pi run inside Claude Code inherits CLAUDE_CODE_SESSION_ID)
    are refused instead of guessed — the first in TOOL_ENV order would read and write another tool's session file."""
    tool, sid = os.environ.get("WL_TOOL"), os.environ.get("WL_SESSION_ID")
    how = "WL_TOOL" if tool else None
    if getattr(args, "tool", None):
        tool, how = args.tool, "--tool 지정"
    if getattr(args, "session", None):
        sid = args.session
    if not (tool and sid):
        found = [(name, env) for name, env in TOOL_ENV if os.environ.get(env) and (not tool or tool == name)]
        if not tool and len(found) > 1:
            raise ToolAmbiguous(f"도구를 확정할 수 없습니다: {', '.join(f'{env}({name})' for name, env in found)}가 함께 있습니다. "
                                "--tool <codex|claude|agy|pi>를 지정하세요.")
        if found:
            name, env = found[0]
            tool, sid, how = name, sid or os.environ[env], how or f"환경변수 {env}에서 추정"
    if not (tool and sid):
        raise Reject("세션을 확인할 수 없습니다. --tool <codex|claude|agy|pi> --session <ID>를 지정하세요.")
    return tool, sid, how


def identity(args):
    return identity_how(args)[:2]


def call_tool(args):
    """2.37.0 (U36): this call's tool for the show limit of use·show — --tool, then WL_TOOL, then the one tool session variable
    set (identity_how's order; no session id needed). None when none is set or two or more are (that case is refused before
    by try_identity/identity, U16, so it never reaches the limit). A Codex shell has CODEX_THREAD_ID, so a call without
    --tool is limited too."""
    if getattr(args, "tool", None):
        return args.tool
    if os.environ.get("WL_TOOL"):
        return os.environ["WL_TOOL"]
    found = [name for name, env in TOOL_ENV if os.environ.get(env)]
    return found[0] if len(found) == 1 else None


def call_note(tool, sid, how):
    """2.27.0 (U16): the end of a refusal that depends on this session's file — which session this call was judged to be."""
    return f" (이 호출: tool={tool} session={sid}, {how})"


def hook_tool(tool):
    """The HOOK_TOOLS row of a tool; any other name (or None) gets claude's row."""
    return HOOK_TOOLS.get(tool) or HOOK_TOOLS["claude"]


def try_identity(args):
    """identity, or None when no session can be found (a call outside any tool session). Two tool session variables are still
    refused (2.27.0, N-1): guessing would read another tool's session, and None would hide the cause."""
    try:
        return identity(args)
    except ToolAmbiguous:
        raise
    except Reject:
        return None


@contextmanager
def locked(d):
    """The one .worklog/.lock: ledger appends, index updates and every session-file read→update→write happen inside it.
    Not re-entrant: never call a locking command handler (show, verify, …) while holding it."""
    if (d / ".lock").is_symlink():  # open(..., "w")는 링크를 따라가 밖의 파일을 비운다
        raise Reject(f"{d / '.lock'}는 심볼릭 링크입니다. 사용자에게 보고하세요.")
    with open(d / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def write_atomic(path, text):
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# --- 세션 보조 파일 (원장 아님) ---

def session_path(d, tool, sid):
    return d / "sessions" / re.sub(r"[^A-Za-z0-9._-]", "_", f"{tool}_{sid}.json")


REASSIGNED_MAX = 20  # session "reassigned" marks kept (2.26.0)
SESSION_TURNS = ("turn", "saved_turn", "skipped_turn", "selected_turn", "blocked_turn")  # blocked_turn (2.24.0): the turn the Stop hook already blocked once


class SessionCorrupt(Exception):
    pass


AGY_HOLDS = ("blocked", "rerun", "passed", "clear")
# agy_hold (2.39.0): the Stop hook blocks → "blocked"; a new PreInvocation then (the re-run) → "rerun"; a Stop judged then passes
# and makes it "passed" (a Stop with no new PreInvocation since the block passes too but leaves "blocked": it is not the
# re-run's); the first new PreInvocation with invocationNum 0 (or none) after that → "clear". While not "clear" no Stop is
# blocked, so one block lasts until a user message has started after the re-run's Stop passed, within the delivery-order model
# of docs/FORMAT.md 'Hook 중복' (outside it the boundary can shift). Absent (a session file of an earlier core): agy_hold_of
# reads the stage this core would have reached from turn, blocked_turn and in_turn
AGY_RECENT = 4  # agy_recent (2.39.0): the last PreInvocation keys seen; while a block holds, a key among them is a late duplicate


def new_session():
    return {"current_work": None, "last_seen": {}, "hooks_seen": {}, "in_turn": False, "agy_pre": None, "agy_stop": None,
            "hook_keys": {}, "new_work_turn": None, "new_work_id": None, "new_work_from": None, "reassigned": [], "missing_noted": [],
            **dict.fromkeys(SESSION_TURNS, 0)}  # in_turn (2.24.1): a model call of this turn has started. agy_pre/agy_stop (2.24.2): last PreInvocation/Stop event seen, so a hook registered twice (project + user hooks.json) acts once
    # hook_keys (2.25.0): the last SessionStart / UserPromptSubmit / Stop key of claude·codex hooks (a second identical call is a
    # duplicate registration and does nothing). new_work_turn (2.25.0): the turn of this session's last new-work.
    # new_work_id (2.26.0): the id that new-work was creating, written with new_work_turn before index.json (retry marker).
    # reassigned (2.26.0): ["<right id>:<refiled event id>@<turn>", …] (last REASSIGNED_MAX) written with current_work by
    # reassign's session step. missing_noted (2.27.0): ["<work id>:path(Eid)", …] missing artifacts already reported to this
    # session (an entry without the work id, from a pre-release 2.27.0 build, matches nothing: that file is reported once more).
    # new_work_from (2.27.0): "<wrong id>:<E0001,E0002>" when reassign --new wrote new_work_id (None for new-work): a re-run of the
    # same command by this session continues only the work this marker names
    # size_noted (2.39.0, not a default key: absent = none): the work ids the agy turn-start size line was given for in this
    # conversation, in that order (load_session keeps it once written)
    # agy_hold, agy_recent (2.39.0, agy only, not default keys): see AGY_HOLDS and AGY_RECENT


def load_session(d, tool, sid):
    """Missing keys get defaults; None if absent; SessionCorrupt if unreadable."""
    path = session_path(d, tool, sid)
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise SessionCorrupt(path)
    if not isinstance(data, dict):
        raise SessionCorrupt(path)
    s = new_session()
    s.update({k: data[k] for k in s if k in data})
    if "size_noted" in data:  # 2.39.0: kept only once written (absent = none noted), so other session files stay as they were
        v = data["size_noted"]  # a list of work ids; a string (an earlier 2.39.0 build) is one id; anything else is none
        v = [v] if isinstance(v, str) else [x for x in v if isinstance(x, str)] if isinstance(v, list) else []
        s["size_noted"] = list(dict.fromkeys(v))
    if data.get("agy_hold") in AGY_HOLDS:  # 2.39.0 agy keys, kept only once written; a bad value counts as absent
        s["agy_hold"] = data["agy_hold"]
    if "agy_recent" in data:
        v = data["agy_recent"]
        s["agy_recent"] = [x for x in v if isinstance(x, str)][-AGY_RECENT:] if isinstance(v, list) else []
    if not (isinstance(s["hook_keys"], dict) and all(isinstance(v, str) for v in s["hook_keys"].values())):
        s["hook_keys"] = {}  # 2.25.0 helper keys: a bad value only loses duplicate detection, it never makes the file corrupt
    if type(s["new_work_turn"]) is not int:
        s["new_work_turn"] = None
    if not isinstance(s["new_work_id"], str):
        s["new_work_id"] = None
    if not isinstance(s["new_work_from"], str):
        s["new_work_from"] = None  # a bad value only refuses a reassign --new re-run as a slug clash
    if not (isinstance(s["reassigned"], list) and all(isinstance(x, str) for x in s["reassigned"])):
        s["reassigned"] = []  # a bad value only loses the "user moved on" judgement of a reassign re-run
    if not (isinstance(s["missing_noted"], list) and all(isinstance(x, str) for x in s["missing_noted"])):
        s["missing_noted"] = []  # a bad value only reports a missing artifact once more
    if (any(type(s[k]) is not int for k in SESSION_TURNS)
            or not (s["current_work"] is None or isinstance(s["current_work"], str))
            or not isinstance(s["last_seen"], dict) or any(type(v) is not int for v in s["last_seen"].values())
            or not isinstance(s["hooks_seen"], dict) or any(not isinstance(v, str) for v in s["hooks_seen"].values())):
        raise SessionCorrupt(path)
    return s


def session_or_new(d, tool, sid):
    try:
        return load_session(d, tool, sid) or new_session()
    except SessionCorrupt:
        return new_session()  # 손상 파일은 새로 만든다


def update_session(d, tool, sid, seen=None, **changes):
    """Call inside locked(d). seen=(work id, seq) records what this session has read of that work."""
    s = session_or_new(d, tool, sid)
    s.update(changes)
    if seen:
        s["last_seen"][seen[0]] = seen[1]
    path = session_path(d, tool, sid)
    path.parent.mkdir(exist_ok=True)
    write_atomic(path, json.dumps(s, ensure_ascii=False) + "\n")
    return s


def mark_seen_if_current(d, tool, sid, wid, before, after):
    """A session that had read this work up to `before` has read its own event too (archive/reopen, reassign, rename)."""
    if session_or_new(d, tool, sid)["last_seen"].get(wid, 0) == before:
        update_session(d, tool, sid, seen=(wid, after))


def mark_hook(d, who, name):  # SessionStart also resets in_turn (2.24.1): a new or resumed session starts outside a turn
    """Inside locked(d): record that hook `name` ran for this session (self-diagnosis shown by save·skip·verify)."""
    seen = dict(session_or_new(d, *who)["hooks_seen"], **{name: now()})
    update_session(d, *who, hooks_seen=seen, **({"in_turn": False} if name == "SessionStart" else {}))


# --- 갱신 알림 (tools/update.py가 한다. Hook은 캐시 파일만 읽고, 하루 한 번 배경 검사를 띄울 뿐 기다리지 않는다. 적용은 사용자가 `update`를 칠 때만) ---

UPDATE_PY = Path(__file__).resolve().parents[1] / "tools" / "update.py"
WL_HOME = Path(os.environ.get("WL_HOME") or Path.home() / ".worklog")
UPDATE_MODES = ("notify", "off")
CHECK_EVERY = datetime.timedelta(hours=24)


def home_json(name):
    return json_dict(WL_HOME / name)


def auto_mode():
    """WL_HOME/config.json "auto": "off" keeps the 2.24 behaviour in folders that are not connected (wait for `새 작업:`);
    anything else, or no key, is "on" (2.25.0, user decision). A project's .worklog/off still wins inside it."""
    return "off" if home_json("config.json").get("auto") == "off" else "on"


def update_mode():
    """notify by default for a git clone of the repo; a plain copy (no .git) has nothing to check."""
    m = home_json("config.json").get("update")
    return m if m in UPDATE_MODES else ("notify" if (UPDATE_PY.parents[1] / ".git").exists() else "off")


def recent(stamp, within=CHECK_EVERY):
    try:
        at = datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return False
    return datetime.datetime.now(datetime.timezone.utc) - at < within


def spawn_update_check():
    """SessionStart: start `update.py background` (fetch + cache only) detached at most once a day. Never waits, never fails the hook.
    The cache's checked_at is claimed first so parallel sessions do not start it twice."""
    try:
        if update_mode() == "off" or not UPDATE_PY.is_file():
            return
        cache = home_json("update.json")
        if recent(cache.get("checked_at")):
            return
        WL_HOME.mkdir(parents=True, exist_ok=True)
        write_atomic(WL_HOME / "update.json", json.dumps(dict(cache, checked_at=now()), ensure_ascii=False))
        subprocess.Popen([sys.executable, "-B", str(UPDATE_PY), "background"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except (OSError, ValueError):
        pass


def update_note():
    """SessionStart lines from the cache file only (no network): the core line, then one line per module with a newer tag (2.28.0, U22).
    2.28.0 (U17): every line is a [Worklog …] head and one thing to do; the agent never updates on its own."""
    cache, mode = home_json("update.json"), update_mode()
    if mode == "off" or not cache:
        return ""
    return core_update_line(cache) + module_update_lines(cache)


CHANGELOG_URL = "https://github.com/BUGGIEEEEE/worklog/blob/{tag}/CHANGELOG.md"  # 2.28.0: the new-version line's "바뀐 것"


def core_update_line(cache):
    cmd = f"python3 -B {shlex.quote(str(Path(__file__).resolve()))} update"
    changelog = UPDATE_PY.parents[1] / "CHANGELOG.md"
    applied = cache.get("applied") or {}
    if isinstance(applied, dict) and applied.get("to") == VERSION and recent(applied.get("at")):
        return (f"[Worklog 갱신] 코어를 v{applied.get('from')}에서 v{VERSION}으로 갱신했다({applied.get('at')}). "
                f"바뀐 것: {changelog} {VERSION} 절. 되돌리려면 사용자가 실행: {cmd} rollback\n")
    if cache.get("latest_major"):
        return (f"[Worklog 갱신 안내] 새 주 버전 v{cache['latest_major']} 사용 가능(현재 {VERSION}). 기록 구조가 바뀐다. "
                f"에이전트는 자동 갱신하지 않는다. 사용자가 {changelog}의 마이그레이션 안내를 따라 직접 옮긴다.\n")
    latest = cache.get("latest")
    if latest and (parse_version(latest) or (0,)) > (parse_version(VERSION) or (0,)):
        if cache.get("error"):
            return (f"[Worklog 갱신 실패] v{latest} 갱신 실패: {cache['error']}. 에이전트는 다시 시도하지 않는다. "
                    f"사용자가 원인을 확인한 뒤 실행: {cmd}\n")
        tag = "v" + ".".join(map(str, parse_version(latest)))  # before the update the local CHANGELOG lacks that section (fetch --tags
        # leaves the work tree as is, a copied install has no git at all), so the line points at the tagged file on GitHub
        return (f"[Worklog 갱신 안내] v{latest} 사용 가능(현재 {VERSION}). 바뀐 것: {CHANGELOG_URL.format(tag=tag)}. "
                f"에이전트는 자동 갱신하지 않는다. 사용자가 실행: {cmd}\n")
    return ""


MODULES = ("worklog-mods", "worklog-jev", "worklog-global", "worklog-scan")  # 2.28.0 (U22): extension modules the update check knows


def installed_modules():
    """WL_HOME/modules.json (written by the module installers, read only here): {name: version} of the known modules.
    A missing or broken file, or a broken entry, is ignored."""
    reg = home_json("modules.json")
    return {n: reg[n]["version"] for n in MODULES
            if isinstance(reg.get(n), dict) and isinstance(reg[n].get("version"), str) and parse_version(reg[n]["version"])}


def module_update_lines(cache):
    """One line per installed module whose latest tag (cache "modules", written by update.py) is newer than the version in
    modules.json now — a module updated since the last check is not announced again."""
    found = cache.get("modules")
    if not isinstance(found, dict):
        return ""
    out = ""
    for name, current in installed_modules().items():
        latest = (found.get(name) or {}).get("latest") if isinstance(found.get(name), dict) else None
        if isinstance(latest, str) and (parse_version(latest) or (0,)) > parse_version(current):
            out += (f"[Worklog 갱신 안내] 모듈 {name} v{latest} 사용 가능(현재 v{current}). 에이전트는 자동 갱신하지 않는다. "
                    "사용자가 그 모듈의 설치기로 갱신한다.\n")
    return out


def cmd_update(args):
    """update [check|rollback] [--mode notify|off]: runs tools/update.py and prints its JSON. Only this applies an update."""
    action = args.arg or "apply"
    if action not in ("check", "apply", "rollback"):
        raise Reject("update 형식: update [check|rollback] [--mode notify|off]")
    cmd = [sys.executable, "-B", str(UPDATE_PY), action, "--root", str(Path(args.root).resolve())]
    if args.mode:
        cmd += ["--mode", args.mode]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise Reject(f"update.py 실패: {(p.stderr or p.stdout).strip()[:300]}")
    print(p.stdout, end="")


# --- 연결 (2.21.0: 사용자 범위 설치에서는 new-work가 만든 .worklog/가 연결 신호다. 설치기의 --root 모드도 같은 함수를 쓴다) ---

GITIGNORE_LINES = (".worklog/",)
GITIGNORE_OLD = (".worklog/sessions/", ".worklog/.lock")  # written by 2.11.0–2.17.x; replaced by GITIGNORE_LINES
IGNORES_WORKLOG = {".worklog", ".worklog/", "/.worklog", "/.worklog/"}


def gitignore_text(path):
    """New .gitignore content: the old Worklog lines dropped and `.worklog/` appended unless .worklog is already ignored.
    None when nothing changes (or the file is unreadable as text)."""
    try:
        current = path.read_text() if path.exists() else ""
    except (OSError, UnicodeDecodeError):
        return None
    kept = [line for line in current.splitlines(keepends=True) if line.strip() not in GITIGNORE_OLD]
    body = "".join(kept)
    if not ({line.strip() for line in kept} & IGNORES_WORKLOG):
        body = body if (not body or body.endswith("\n")) else body + "\n"
        body += "".join(line + "\n" for line in GITIGNORE_LINES)
    return None if body == current else body


def register_install(root, tool):
    """Append {root: [tool, ...]} to WL_HOME/installs.json so uninstall_project.py --all-projects can find this project.
    Best effort: an unwritable home never fails the caller (returns None)."""
    registry = WL_HOME / "installs.json"
    try:
        data = json_dict(registry)
        tools = data.get(str(root))
        tools = [t for t in tools if isinstance(t, str)] if isinstance(tools, list) else []
        if tool not in tools:
            tools.append(tool)
        data[str(root)] = tools
        WL_HOME.mkdir(parents=True, exist_ok=True)
        registry.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        return str(registry)
    except OSError:
        return None


def mark_connected(d, tool):
    """install.json[tool] = {version, connected_at, scope: "user"} unless the tool already has an entry (a project-level
    install keeps its rules_src_sha). True when written."""
    path = d / "install.json"
    data = json_dict(path)
    if isinstance(data.get(tool), dict):
        return False
    data[tool] = {"version": VERSION, "connected_at": now(), "scope": "user"}
    write_atomic(path, json.dumps(data, ensure_ascii=False, indent=1) + "\n")
    return True


def connect(root, tool):
    """What the installer's --root mode did for a project, done by new-work when it has just created .worklog/ (user-scope
    install): the `.worklog/` line in .gitignore of a git project (no backup: one appended line), the registry entry and
    the manifest entry. Best effort — (changed paths, notes about what failed)."""
    changed, notes = [], []
    if (root / ".git").exists():
        gi = root / ".gitignore"
        try:
            if gi.is_symlink():
                raise OSError("심볼릭 링크")
            text = gitignore_text(gi)
            if text is not None:
                write_atomic(gi, text)
                changed.append(str(gi))
        except OSError as e:
            notes.append(f".gitignore에 .worklog/ 줄을 더하지 못함({e}). 기록이 커밋되지 않게 직접 추가하세요.")
    registry = register_install(root, tool)
    if registry:
        changed.append(registry)
    else:
        notes.append(f"{WL_HOME / 'installs.json'}에 등록하지 못함(제거기 --all-projects 목록에 빠짐).")
    try:  # the home folder as a project: its .worklog is WL_HOME, whose install.json is the user-level manifest (left alone)
        if not is_wl_home(root / ".worklog") and mark_connected(root / ".worklog", tool):
            changed.append(str(root / ".worklog" / "install.json"))
    except OSError as e:
        notes.append(f"install.json을 쓰지 못함({e}).")
    return changed, notes


# --- 산출물 누락 (save·skip·show·use·SessionStart는 이 세션 것만 한 번 알리고, verify는 전부 검사) ---

ARTIFACTS_MISSING = "이 세션이 기록한 산출물이 실제 파일에 없다"


def own_missing_artifacts(d, events, state, who):
    """["path(Eid)"] for artifacts this session recorded whose file is gone (rewind code restore, deletion).
    Only this session's: a file another session or the user removed on purpose is not nagged every turn (verify checks all).
    2.30.0 (U28 B10): a closed artifact is not reported either (it stays in state.json; verify still checks it)."""
    if not who or not state.get("artifacts"):
        return []
    tool, sid = who
    by_id = {e["id"]: e for e in events}
    out = []
    for a in state["artifacts"]:
        ev = by_id.get(a.get("event"))
        if ev and ev.get("tool") == tool and ev.get("session_id") == sid and not a.get("closed") and not (d.parent / a["path"]).is_file():
            out.append(f"{a['path']}({a['event']})")
    return out


def note_once(d, who, wid, missing, record=True):
    """Inside locked(d), 2.27.0 (U12 A): the entries of `missing` ("path(Eid)") of work `wid` not yet reported to this session,
    recorded in its missing_noted as "<wid>:path(Eid)" so show·use·SessionStart·save·skip report each one once per session; the
    work id keeps another work's same path(Eid) apart (N-2). A file that comes back and goes again is
    not reported again in that session (simple rule); verify still checks every artifact. record=False (2.39.0): the same
    entries, nothing written (the agy turn-start size line measures the injection without marking anything)."""
    if not (who and missing):
        return []
    s = session_or_new(d, *who)
    new = [m for m in missing if f"{wid}:{m}" not in s["missing_noted"]]
    if new and record:
        update_session(d, *who, missing_noted=s["missing_noted"] + [f"{wid}:{m}" for m in new])
    return new


def missing_once(d, who, wid, events, state, record=True):
    """Inside locked(d): this session's missing artifacts of work `wid` not reported to it yet (own_missing_artifacts, then note_once)."""
    return note_once(d, who, wid, own_missing_artifacts(d, events, state, who), record)


def artifacts_note(missing):
    """Text line for show·use·SessionStart (output only, never in state.md)."""
    return (f"[Worklog 산출물 없음] {ARTIFACTS_MISSING}: {', '.join(missing)}. 되감기(rewind) 코드 복원이나 이동·삭제가 원인일 수 있다. "
            "사용자에게 한 번 알린다(이 세션에는 다시 보이지 않는다). 옮겼거나 지웠다고 확인하면 save의 artifacts_moved·artifacts_gone으로 적는다.\n") if missing else ""


def artifacts_check(d, state):
    """verify: every artifact — missing files and changed hashes. Not an error: a recorded file may change afterwards."""
    arts = state.get("artifacts", [])
    missing, changed = [], 0
    for a in arts:
        p = d.parent / a["path"]
        if not p.is_file():
            missing.append(f"{a['path']}({a['event']})")
        elif sha(p.read_bytes()) != a.get("sha256"):
            changed += 1
    return {"missing": missing, "changed": changed, "checked": len(arts)}


# --- 진단 (save·skip·show·use 결과와 SessionStart 주입의 경고: 설치 사본·코어 버전·worktree·Hook) ---

RULES_SRC = Path(__file__).resolve().parents[1] / "adapters" / "rules.md"
INSTALLER = Path(__file__).resolve().parents[1] / "tools" / "install_project.py"


def rules_src_sha():
    try:
        return hashlib.sha256(RULES_SRC.read_bytes()).hexdigest()
    except OSError:
        return None


def manifest_entry(path, tool):
    """install.json[tool] as a dict, or None when the file, the entry or the JSON is missing or broken."""
    entry = json_dict(path).get(tool)
    return entry if isinstance(entry, dict) else None


def install_report(d, tool):
    """{"warning_install": ...} when the manifest says this tool's rules copy was made from a different adapters/rules.md.
    A project-level install (.worklog/install.json entry with rules_src_sha) is compared there; a folder that was only
    connected by new-work (entry with scope "user") or has no entry is compared with the user-level manifest
    WL_HOME/install.json (2.21.0). Anything missing or broken means no warning and no error."""
    # 2.26.0: the home folder as a project has WL_HOME as its store, whose install.json is the user-level manifest: user scope
    entry = None if is_wl_home(d) else manifest_entry(d / "install.json", tool)
    user = entry is None or entry.get("scope") == "user"
    if user:
        entry = manifest_entry(WL_HOME / "install.json", tool)
        if entry is None:
            return {}
    recorded, current = entry.get("rules_src_sha"), rules_src_sha()
    if not (isinstance(recorded, str) and current) or recorded == current:
        return {}
    where = "--user" if user else f"--root {shlex.quote(str(d.parent))}"
    return {"warning_install": f"규칙 사본이 설치 당시(v{entry.get('version') or '?'})와 다릅니다(코어 {VERSION}). "
                               f"python3 -B {shlex.quote(str(INSTALLER))} --tool {tool} {where} 를 다시 실행하세요."}


def core_report(events):
    """{"warning_core": ...} when any event carries a `core` with a newer major or minor number than this VERSION
    (patch differences are text-only by the numbering rule; older events without `core`, or unparsable values, never warn).
    FORMAT is untouched, so nothing is refused."""
    mine = parse_version(VERSION)[:2]
    newer = [ev["core"] for ev in events if (parse_version(ev.get("core")) or mine)[:2] > mine]
    if not newer:
        return {}
    top = max(newer, key=parse_version)
    return {"warning_core": f"이 기록은 코어 {top}이 썼습니다(현재 {VERSION}). 코어를 갱신하세요."}


def worktree_report(d):
    """{"warning_worktree": ...} when the project root is a git worktree (.git is a file, not a directory): its ledger diverges from the main checkout."""
    return {"warning_worktree": WORKTREE_WARNING} if (d.parent / ".git").is_file() else {}


def hooks_report(d, tool, sid):
    """{"hooks": {...}} for JSON results, plus "warning" when this session has no hook record at all (none of the three ran:
    not trusted, not installed, or another session id) and "warning_worktree" inside a git worktree. Pi has no hooks, so only
    the worktree warning is reported for it. A missing UserPromptSubmit alone is not a warning: a turn started by `!` shell
    input or by another session's notification does not fire it (observed 2026-10-15), while SessionStart and Stop still run."""
    seen = session_or_new(d, tool, sid)["hooks_seen"]
    if set(seen) == {"connect"}:  # 2.26.0 (D48): first connection turn, no hook has had a session file to mark yet → unknown, not false
        out = {"hooks": dict.fromkeys(("session_start", "turn_start", "stop")), "notice": FIRST_CONNECT_NOTICE}
    else:
        out = {"hooks": {"session_start": "SessionStart" in seen, "turn_start": "UserPromptSubmit" in seen, "stop": "Stop" in seen}}
    if not seen and hook_tool(tool)["hook_warning"]:  # "connect" (new-work created .worklog/ in this session, 2.21.0): the hooks ran before there was a session file to mark.
        out["warning"] = HOOK_WARNING  # pi: hooks exist only with the user-level extension (2.24.0); a project-level install has none, so no warning
    out.update(install_report(d, tool))
    out.update(worktree_report(d))
    return out


def hooks_note(d, who):
    """Text warning line for use (text output) when hooks look inactive."""
    if not who:
        return ""
    report = hooks_report(d, *who)
    note = f"[Worklog Hook 경고] {HOOK_WARNING}\n" if "warning" in report else ""
    if "warning_install" in report:
        note += f"[Worklog 사본 경고] {report['warning_install']}\n"
    if "warning_worktree" in report:
        note += f"[Worklog worktree 경고] {report['warning_worktree']}\n"
    return note


# --- 작업 목록 (index.json) ---

def load_index(d):
    """index.json or None when absent. A format-1 ledger at the top of .worklog is refused (migrate first)."""
    if (d / "events.jsonl").exists():
        raise Reject("형식 1 기록(.worklog/events.jsonl)이 있습니다. tools/migrate_v1_to_v2.py로 먼저 이전하세요. 사용자에게 보고하세요.")
    try:
        data = json.loads((d / "index.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise Reject(f"index.json을 읽을 수 없습니다({e}). 고치지 말고 사용자에게 보고하세요.")
    if not (isinstance(data, dict) and data.get("format") == FORMAT and isinstance(data.get("works"), dict)):
        raise Reject(f"index.json이 {FORMAT} 형식이 아닙니다. 고치지 말고 사용자에게 보고하세요.")
    for wid, w in data["works"].items():
        problem = entry_problem(wid, w)
        if problem:
            raise Reject(f"index.json의 작업 {wid} 항목이 손상됨: {problem}. 고치지 말고 사용자에게 보고하세요.")
    return data


def entry_problem(wid, w):
    """What is wrong with one index entry, or None."""
    if not (len(wid) <= ID_MAX and WORK_ID.fullmatch(wid)):
        return "작업 id 형식이 아님"
    if not isinstance(w, dict):
        return "객체가 아님"
    for key in ("title", "created_at", "updated_at"):
        if not isinstance(w.get(key), str) or not w[key]:
            return f"{key}가 비어 있지 않은 문자열이 아님"
    if w.get("status") not in STATUSES:
        return f"status가 {STATUSES} 중 하나가 아님"
    if type(w.get("last_seq")) is not int or w["last_seq"] < 0:
        return "last_seq가 0 이상의 정수가 아님"
    return None


def index_or_new(d):
    return load_index(d) or {"format": FORMAT, "works": {}}


def write_index(d, index):
    """Call inside locked(d)."""
    write_atomic(d / "index.json", json.dumps(index, ensure_ascii=False, indent=1) + "\n")


def contained(path, parent):
    """Refuse a link, or an existing path that resolves outside parent (works/ and works/<id>, also before creation)."""
    if path.is_symlink() or (os.path.lexists(path) and not path.resolve().is_relative_to(parent.resolve())):
        raise Reject(f"{path}가 심볼릭 링크이거나 {parent} 밖을 가리킵니다. 쓰지 않고 중단합니다. 사용자에게 보고하세요.")
    return path


def works_root(d):
    return contained(d / "works", d)


def work_dir(d, wid):
    if not (isinstance(wid, str) and len(wid) <= ID_MAX and WORK_ID.fullmatch(wid)):
        raise Reject(f"작업 id 형식이 아닙니다: {wid!r}")
    return contained(works_root(d) / wid, d / "works")


def title_slug(title):
    """Title → ASCII slug (a-z, 0-9, '-', ≤40), '' when nothing ASCII is left (make_id's base before the 'work' fallback)."""
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:ID_MAX].strip("-")


def make_id(title, taken):
    """Title → ASCII slug (a-z, 0-9, '-', ≤40); 'work' when nothing ASCII or only digits is left ("던전디펜스 1화" → "1" is
    not a usable id); '-2', '-3' on collision."""
    base = title_slug(title)
    if not base or base.replace("-", "").isdigit():
        base = "work"
    wid, n = base, 1
    while wid in taken:
        n += 1
        wid = base[:ID_MAX - len(f"-{n}")].strip("-") + f"-{n}"
    return wid


def sorted_works(works):
    """ACTIVE … CANCELLED, newest update first within a status."""
    items = sorted(works.items(), key=lambda x: x[1].get("updated_at") or "", reverse=True)
    return sorted(items, key=lambda x: STATUSES.index(x[1].get("status")) if x[1].get("status") in STATUSES else len(STATUSES))


def work_list(index):
    return "; ".join(f"{i} · {w.get('title')} · {w.get('status')}" for i, w in sorted_works(index["works"])) or "(없음)"


def no_work_msg(index):
    return ("현재 작업이 없습니다. 사용자가 지정한 작업으로 use <id> --quote 또는 new-work \"제목\" --quote 후 저장하세요. "
            f"작업 목록: {work_list(index)}")


def entry(index, wid):
    if not isinstance(wid, str) or wid not in index["works"]:
        raise Reject(f"없는 작업입니다: {wid}. 작업 목록: {work_list(index)}")
    return index["works"][wid]


# --- 원장과 투영 (형식 1과 같은 사건 구조) ---

def read_events(wd):
    path = wd / "events.jsonl"
    if not path.exists():
        return [], None
    events, prev = [], None
    for n, raw in enumerate(path.read_bytes().splitlines(), 1):
        if not raw.strip():
            continue
        try:
            ev = json.loads(raw)
        except ValueError:
            ev = None
        if not isinstance(ev, dict) or ev.get("prev") != prev or ev.get("seq") != len(events) + 1:
            raise Reject(f"{wd.name}/events.jsonl {n}행의 연결(seq/prev)이 맞지 않습니다. 고치지 말고 사용자에게 보고하세요.")
        events.append(ev)
        prev = sha(raw)
    return events, prev


def empty_state():
    return {"format": FORMAT, "seq": 0, "goal": None, "status": "ACTIVE", "decisions": [],
            "constraints": [], "waiting": [], "next_action": None, "artifacts": [],
            "superseded": [], "removed_constraints": [], "updated_at": None, "updated_by": None}


def apply(state, ev):
    """Pure fold of one event into state. Raises Reject on invalid references.
    Decisions and constraints carry source = "user" (event type REQUEST/APPROVAL/D_USER) or "model" (any other type).
    A decision may carry its own "source": "model" (a model proposal saved in a user event)."""
    s = json.loads(json.dumps(state))
    c, eid = ev.get("changes", {}), ev["id"]
    source = "user" if ev.get("type") in USER_TYPES else "model"
    if c.get("goal") is not None:
        if s["goal"]:
            raise Reject("목표는 처음 한 번만 정합니다. 바뀐 목표는 decisions로 남기세요.")
        s["goal"] = c["goal"]
    ids = {x["id"] for x in s["decisions"]}
    for did, why in (c.get("decisions_remove") or {}).items():  # 2.25.0: only reassign writes it (a misfiled decision leaves this work)
        if did not in ids:
            raise Reject(f"decisions_remove {did}: 유효 결정에 없는 ID입니다. 현재: {sorted(ids)}")
        s["decisions"] = [x for x in s["decisions"] if x["id"] != did]
        s["superseded"].append({"id": did, "by_event": eid, "reason": why})
        ids.discard(did)
    for d in c.get("decisions", []):
        rep = d.get("replaces")
        if rep:
            if rep not in ids:
                raise Reject(f"replaces={rep}: 유효 결정에 없는 ID입니다. 현재: {sorted(ids)}")
            s["decisions"] = [x for x in s["decisions"] if x["id"] != rep]
            s["superseded"].append({"id": rep, "by_event": eid})
            ids.discard(rep)
        nid = f"D{ev['next_d']}"
        ev["next_d"] += 1
        item = {"id": nid, "text": d["text"], "event": eid, "source": d.get("source") or source}
        if rep:
            item["replaces"] = rep
        s["decisions"].append(item)
        ids.add(nid)
    cids = {x["id"] for x in s["constraints"]}
    for cid, why in (c.get("constraints_remove") or {}).items():
        if cid not in cids:
            raise Reject(f"constraints_remove {cid}: 유효 제약에 없는 ID입니다. 현재: {sorted(cids)}")
        s["constraints"] = [x for x in s["constraints"] if x["id"] != cid]
        s["removed_constraints"].append({"id": cid, "reason": why, "by_event": eid})
    for text in c.get("constraints", []):  # a {"text", "source"} item (2.25.0, reassign only) keeps the source it had in the other work
        text, src = (text["text"], text.get("source") or source) if isinstance(text, dict) else (text, source)
        s["constraints"].append({"id": f"C{ev['next_c']}", "text": text, "event": eid, "source": src})
        ev["next_c"] += 1
    for key in ("waiting", "next_action", "status"):
        if key in c:
            s[key] = c[key]
    moved = c.get("artifacts_moved") or {}
    if moved:  # 2.26.0: {"<old path>": {"path", "sha256"}}, the whole mapping at once on the list before the move (order-free)
        moves_problem({old: new["path"] for old, new in moved.items()}, [x["path"] for x in s["artifacts"]])
        s["artifacts"] = [dict(moved[x["path"]], event=eid) if x["path"] in moved else x for x in s["artifacts"]]
    gone = {g["path"] for g in c.get("artifacts_gone") or []}
    if gone:  # 2.27.0 (U12 B′): files the user confirmed deleted leave the list, so missing checks and verify skip them
        absent = sorted(gone - {x["path"] for x in s["artifacts"]})
        if absent:
            raise Reject(f"artifacts_gone: 산출물 목록에 없는 경로입니다: {absent}")
        s["artifacts"] = [x for x in s["artifacts"] if x["path"] not in gone]
    for a in c.get("artifacts", []):
        s["artifacts"] = [x for x in s["artifacts"] if x["path"] != a["path"]] + [dict(a, event=eid)]
    close_groups(s, c, ev)
    s["seq"], s["updated_at"], s["updated_by"] = ev["seq"], ev["at"], {"tool": ev["tool"], "session_id": ev["session_id"]}
    return s


def close_groups(s, c, ev):
    """2.30.0 (U28 B2·B3): the optional fields decisions_close {label, ids, note, artifacts?} and decisions_reopen {label} (written
    only by `close` and `reopen --closed`). Closed is a mark beside validity: a closed decision stays valid (replaces may name it,
    the new decision is open), and reopen only takes the mark away. state: the item's "closed": label, and "closed_groups"
    [{label, ids, note, at, event, artifacts, count}] (count = closed decisions still valid), present only when not empty."""
    groups = s.get("closed_groups") or []
    shut = c.get("decisions_close")
    if shut:
        label = shut["label"]
        if any(g["label"] == label for g in groups):
            raise Reject(f"decisions_close: 이미 닫힌 묶음 라벨입니다: {label}")
        valid = {x["id"]: x for x in s["decisions"]}
        bad = [i for i in shut.get("ids") or [] if i not in valid or valid[i].get("closed")]
        paths = {x["path"]: x for x in s["artifacts"]}
        bad += [a for a in shut.get("artifacts") or [] if a not in paths or paths[a].get("closed")]
        if bad:
            raise Reject(f"decisions_close {label}: 열린 유효 결정·산출물이 아닙니다: {bad}")
        for i in shut.get("ids") or []:
            valid[i]["closed"] = label
        for a in shut.get("artifacts") or []:
            paths[a]["closed"] = label
        groups.append({"label": label, "ids": list(shut.get("ids") or []), "note": shut["note"], "at": ev["at"], "event": ev["id"],
                       "artifacts": list(shut.get("artifacts") or []), "count": 0})
    again = c.get("decisions_reopen")
    if again:
        label = again["label"]
        if not any(g["label"] == label for g in groups):
            raise Reject(f"decisions_reopen: 닫힌 묶음에 없는 라벨입니다: {label}")
        for x in s["decisions"] + s["artifacts"]:
            if x.get("closed") == label:
                del x["closed"]
        groups = [g for g in groups if g["label"] != label]
    for g in groups:  # a decision replaced or removed after the close leaves its group: only the count goes down
        g["count"] = sum(1 for x in s["decisions"] if x.get("closed") == g["label"])
    if groups:
        s["closed_groups"] = groups
    else:
        s.pop("closed_groups", None)


# --- 할 일 (2.35.0, U23): changes.tasks [{id, text?, after?, done_when?, status?}] — optional field, readers 2.35.0+ ---
TASK_ID = re.compile(r"T([1-9]\d{0,5})", re.ASCII)
TASK_STATUSES = ("open", "done", "cancelled", "deferred")
TASK_KEYS = ("text", "after", "done_when", "status")
TASK_OPEN = ("open", "deferred")  # an open or deferred predecessor blocks; done·cancelled ones do not
TASK_FORM = ('tasks는 [{"id": "T1", "text": "...", "after": ["T2"], "done_when": "...", "status": "open"}] 형식입니다'
             f"(id는 T+양의 정수, status는 {'·'.join(TASK_STATUSES)}).")


def t_num(tid):
    return int(tid[1:])


def task_input(p):
    """save input tasks → the normalized items of changes.tasks ([] without it). Text is stripped of source tags (the core adds
    them, as for decisions), after is de-duplicated in order, done_when "" or null clears it. Shape only; numbering, references and
    cycles are apply_tasks(strict=True)'s."""
    items = p.get("tasks")
    if items is None:
        return []
    if not isinstance(items, list):
        raise Reject(TASK_FORM)
    out = []
    for x in items:
        if not isinstance(x, dict) or not isinstance(x.get("id"), str) or not TASK_ID.fullmatch(x["id"]):
            raise Reject(TASK_FORM + f" 받은 항목: {json.dumps(x, ensure_ascii=False)}")
        unknown = set(x) - {"id", *TASK_KEYS}
        if unknown:
            raise Reject(f"tasks {x['id']}: 알 수 없는 키 {sorted(unknown)}. 쓸 수 있는 키: id·{'·'.join(TASK_KEYS)}")
        item = {"id": x["id"]}
        if "text" in x:
            if not isinstance(x["text"], str) or not strip_source_tag(x["text"]):
                raise Reject(f"tasks {x['id']}: text는 비어 있지 않은 문자열입니다(출처 태그 [U]/[M]는 코어가 붙인다).")
            item["text"] = strip_source_tag(x["text"])
        if "after" in x:
            if not isinstance(x["after"], list) or not all(isinstance(a, str) and TASK_ID.fullmatch(a) for a in x["after"]):
                raise Reject(f'tasks {x["id"]}: after는 ["T1"]처럼 같은 작업의 할 일 번호 목록입니다([]면 선행을 비운다).')
            item["after"] = list(dict.fromkeys(x["after"]))
        if "done_when" in x:
            if x["done_when"] is not None and not isinstance(x["done_when"], str):
                raise Reject(f"tasks {x['id']}: done_when은 문자열입니다(\"\"나 null이면 지운다).")
            item["done_when"] = (x["done_when"] or "").strip() or None
        if "status" in x:
            if x["status"] not in TASK_STATUSES:
                raise Reject(f"tasks {x['id']}: status는 {'·'.join(TASK_STATUSES)} 중 하나입니다.")
            item["status"] = x["status"]
        if len(item) == 1:
            raise Reject(f"tasks {x['id']}: 바꿀 키가 없습니다({'·'.join(TASK_KEYS)} 중 하나 이상).")
        out.append(item)
    ids = [x["id"] for x in out]
    dup = sorted({i for i in ids if ids.count(i) > 1}, key=t_num)
    if dup:
        raise Reject(f"tasks: 같은 번호가 한 save에 두 번 있습니다: {dup}")
    return out


def task_graph_problem(tasks):
    """The first after problem of a task map {id: task}: a reference to itself or to a task not in the work, or a cycle. None."""
    for tid in sorted(tasks, key=t_num):
        for a in tasks[tid]["after"]:
            if a == tid:
                return f"{tid}의 after에 자기 자신이 있습니다"
            if a not in tasks:
                return f"{tid}의 after {a}: 이 작업에 없는 할 일입니다. 현재: {sorted(tasks, key=t_num)}"
    state = {}
    for start in sorted(tasks, key=t_num):  # depth-first, iterative: 0 = on the path, 1 = done
        if start in state:
            continue
        path, stack = [], [(start, iter(tasks[start]["after"]))]
        state[start] = 0
        path.append(start)
        while stack:
            node, it = stack[-1]
            nxt = next(it, None)
            if nxt is None:
                state[node] = 1
                stack.pop()
                path.pop()
            elif state.get(nxt) == 0:
                cyc = path[path.index(nxt):] + [nxt]
                return "after가 순환합니다: " + " → ".join(cyc)
            elif nxt not in state:
                state[nxt] = 0
                path.append(nxt)
                stack.append((nxt, iter(tasks[nxt]["after"])))
    return None


def task_after(value, tid, strict):
    """An item's after as a list of strings. None is []. Anything else that is not a list of strings (a hand-edited ledger):
    strict → Reject naming the task; not strict → [] for a non-list, the string entries of a list."""
    if value is None:
        return []
    if isinstance(value, list) and all(isinstance(a, str) for a in value):
        return list(value)
    if strict:
        raise Reject(f"tasks {tid}: after는 할 일 번호(문자열) 목록이어야 합니다. 받은 값: {json.dumps(value, ensure_ascii=False)[:80]}")
    return [a for a in value if isinstance(a, str)] if isinstance(value, list) else []


def apply_tasks(tasks, ev, strict=False):
    """One event's changes.tasks over the task map {id: task} (a new map; the same map when the event has none). A known id is
    updated with the keys given; an unknown one is created (status open unless given, source from the event type — or the item's
    own "source", written only by reassign — created = updated = the event id). strict (save, reassign, verify): a new id must be
    the next number (max + 1, in the order written), a new task needs text, and after the whole save the after graph must name
    only tasks of the work, never the task itself, and have no cycle — else Reject. Not strict (fold): applied as far as it goes,
    so a ledger a reader cannot fully check is still shown. 2.35.0 fix (argon): a hand-edited ledger never raises a TypeError here —
    not strict, a tasks value that is not a list, an item that is not an object or has no T# id is skipped, an after that is not a
    list counts as [] (its non-string entries are dropped) and a source that is not a string is the event's; strict (verify)
    reports such an event as one Reject line instead."""
    items = (ev.get("changes") or {}).get("tasks")
    if items is None or items == []:
        return tasks
    if not isinstance(items, list):
        if strict:
            raise Reject(f"tasks는 목록이어야 합니다. 받은 값: {json.dumps(items, ensure_ascii=False)[:80]}")
        return tasks
    out = {k: dict(v, after=list(v["after"])) for k, v in tasks.items()}
    nxt = max((t_num(i) for i in out), default=0) + 1
    source = "user" if ev.get("type") in USER_TYPES else "model"
    for x in items:
        tid = x.get("id") if isinstance(x, dict) else None
        if not (isinstance(tid, str) and TASK_ID.fullmatch(tid)):
            if strict:
                raise Reject(TASK_FORM)
            continue
        if tid in out:
            t = out[tid]
            for k in TASK_KEYS:
                if k in x:
                    t[k] = task_after(x[k], tid, strict) if k == "after" else x[k]
            t["updated"] = ev["id"]
            continue
        if strict and t_num(tid) != nxt:
            raise Reject(f"tasks {tid}: 이 작업에 없는 번호입니다. 새 할 일은 다음 번호 T{nxt}여야 합니다"
                         f"(현재 최대 {'T' + str(nxt - 1) if nxt > 1 else '없음'}, 같은 save 안에서는 적힌 순서대로 이어진다).")
        if not x.get("text"):
            if strict:
                raise Reject(f"tasks {tid}: 새 할 일에는 text가 필요합니다.")
            continue
        own = x.get("source")
        out[tid] = {"id": tid, "text": x["text"], "after": task_after(x.get("after"), tid, strict), "done_when": x.get("done_when"),
                    "status": x.get("status") or "open", "source": own if isinstance(own, str) and own else source,
                    "created": ev["id"], "updated": ev["id"]}
        nxt = max(nxt, t_num(tid) + 1)
    if strict:
        bad = task_graph_problem(out)
        if bad:
            raise Reject(f"tasks: {bad}.")
    return out


def task_map(s):
    return {t["id"]: t for t in s.get("tasks") or []}


def task_problems(events):
    """verify (2.35.0): every event's tasks checked as save checks them (next number, text, after references, cycle), then the
    whole list: T1..Tn without a gap. Returns ["E0004: <problem>", ...] ([] for a clean ledger or one without tasks)."""
    tasks, out = {}, []
    for ev in events:
        try:
            tasks = apply_tasks(tasks, ev, strict=True)
        except Reject as e:
            out.append(f"{ev.get('id')}: {e}")
            tasks = apply_tasks(tasks, ev)
    gaps = [f"T{n}" for n in range(1, max((t_num(i) for i in tasks), default=0) + 1) if f"T{n}" not in tasks]
    if gaps:
        out.append(f"할 일 번호가 빠졌습니다: {gaps}")
    bad = task_graph_problem(tasks)
    if bad and not any(bad in x for x in out):
        out.append(bad)
    return out


def task_flag(t, by):
    """'open·시작 가능', 'open·막힘(T1, T2)' or the stored status (deferred, done, cancelled). Computed, never stored."""
    if t["status"] != "open":
        return t["status"]
    blockers = [a for a in t["after"] if (by.get(a) or {}).get("status") in TASK_OPEN]
    return f"open·막힘({', '.join(blockers)})" if blockers else "open·시작 가능"


def task_line(t, by):
    return f"- {t['id']} [{task_flag(t, by)}] {t['text']}" + (f" — {t['done_when']}" if t.get("done_when") else "") + tag(t)


def task_section(s, ended=True):
    """state.md's '## 할 일' lines ([] without tasks): open·deferred first, then done·cancelled, each by number. ended=False (the
    SessionStart safety net) folds the done·cancelled lines into one count line."""
    tasks = s.get("tasks") or []
    if not tasks:
        return []
    by = {t["id"]: t for t in tasks}
    live = [t for t in tasks if t["status"] in TASK_OPEN]
    done = [t for t in tasks if t["status"] not in TASK_OPEN]
    out = ["", "## 할 일"] + [task_line(t, by) for t in live]
    if ended:
        out += [task_line(t, by) for t in done]
    elif done:
        out.append(f"- 끝난 할 일 {len(done)}건(done·cancelled) 접음 → show")
    return out


STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", re.ASCII)  # now()'s UTC form: the only form save --ts takes and the sort
# reads. ASCII digits only: other Unicode digits (\u0662\u0660\u0662\u0666-…) pass strptime and would sort after every ASCII time


def occurred_at(ev):
    """2.28.0 (U20): when an imported event happened — the refs item {"occurred_at": "<UTC>"} that `save --ts` writes — else None.
    Only a string of exactly the STAMP form counts; any other value (also one written by hand before 2.28.0) is ignored."""
    for r in ev.get("refs") or []:
        if isinstance(r, dict) and isinstance(r.get("occurred_at"), str) and STAMP.fullmatch(r["occurred_at"]):
            return r["occurred_at"]
    return None


def time_order(events):
    """2.28.0 (U19): positions of the events in the order they happened, key (refs occurred_at or carry, seq). carry is the latest
    UTC-stamp at so far (running max), so an event without occurred_at never moves before an event appended earlier: a clock set
    back or an at edited by hand keeps append order, as in 2.27.0. Only an event with occurred_at (save --ts) moves to its time.
    An event whose at is not a UTC stamp keeps the place of the event before it."""
    keyed, carry = [], ""
    for i, ev in enumerate(events):
        at = ev.get("at")
        if isinstance(at, str) and STAMP.fullmatch(at):
            carry = max(carry, at)
        keyed.append((occurred_at(ev) or carry, i))
    return [i for _, i in sorted(keyed)]


def fold(events):
    """State from the ledger. 2.28.0 (U19): applied in time order (time_order), while D·C numbers are counted in append order
    like the E ids, so an event put in between later does not renumber the others or change what a replaces points at.
    seq·updated_at·updated_by come from the last appended event. Same result as before for a ledger without occurred_at."""
    starts, n = [], {"next_d": 1, "next_c": 1}
    for ev in events:
        starts.append(dict(n))
        c = ev.get("changes") or {}
        n = {"next_d": n["next_d"] + len(c.get("decisions") or []), "next_c": n["next_c"] + len(c.get("constraints") or [])}
    s = empty_state()
    for i in time_order(events):
        s = apply(s, dict(events[i], **starts[i]))
    tasks = {}
    for ev in events:  # 2.35.0: tasks in append order (their numbers are checked in that order, like the E ids), never by time
        tasks = apply_tasks(tasks, ev)
    if tasks:  # only when there is one, so a work without tasks keeps its state.json byte for byte
        s["tasks"] = [tasks[k] for k in sorted(tasks, key=t_num)]
    if events:
        last = events[-1]
        s["seq"], s["updated_at"], s["updated_by"] = last["seq"], last["at"], {"tool": last["tool"], "session_id": last["session_id"]}
    return s, n


def tag(item):
    """' [U]' / ' [M]' from an item's source (older state files without source show nothing). 2.30.0 (§2): was [사용자]/[모델]."""
    return {"user": " [U]", "model": " [M]"}.get(item.get("source"), "")


TAG_LEGEND = "[U] 사용자 발언, [M] 모델 판단"  # 2.30.0: the legend in the decisions heading


def is_map(d):
    """2.23.0: "무엇을 먼저 보라"는 안내 결정. 범위가 아니므로 현재 범위 줄에서는 뺀다."""
    return str(d["text"]).lstrip().startswith("Map:")


def decision_text(d):
    """'D5: text (대체: D2) [U]' — state.md's decision line without its list mark (2.39.0: also the save result's decisions_changed)."""
    return f"{d['id']}: {d['text']}" + (f" (대체: {d['replaces']})" if d.get("replaces") else "") + tag(d)


def decision_line(d):
    return "- " + decision_text(d)


def d_num(i):
    return int(str(i)[1:]) if re.fullmatch(r"D\d+", str(i)) else 0


def group_line(g, s):
    """2.30.0 (U28): one closed group as `- <label> (D54–D86 중 32건, 2026-10-23 닫음): <note>` (산출물 k개 when it closed some)."""
    ids = sorted(g["ids"], key=d_num)
    span = (ids[0] if len(ids) == 1 else f"{ids[0]}–{ids[-1]}") + f" 중 {g.get('count', 0)}건" if ids else "결정 없음"
    arts = sum(1 for a in s["artifacts"] if a.get("closed") == g["label"])
    return f"- {g['label']} ({span}" + (f", 산출물 {arts}개" if arts else "") + f", {str(g.get('at'))[:10]} 닫음): {g['note']}"


def live_groups(s):
    """2.30.0: the closed groups state.md lists (and show·use·SessionStart count in the CLOSED_FOLDED heading, 2.38.0) — a group
    whose decisions were all replaced or moved out after the close and that holds no closed artifact is left out there (its
    line would say "중 0건"); show --closed lists every group."""
    return [g for g in s.get("closed_groups") or []
            if g.get("count") or any(a.get("closed") == g["label"] for a in s["artifacts"])]


CLOSED_TOPICS_HINT = ("새 결정을 저장했다. 아래 닫힌 묶음의 주제와 겹치면 show --closed <label>로 옛 결정을 확인하고, "
                      "새 결정이 옛 결정과 다르면 사용자에게 옛 결정을 알린다(새 결정은 그대로 둔다).")
CLOSED_TOPICS_MAX, CLOSED_TOPICS_NOTE = 20, 80


def closed_topics(ev, s):
    """2.38.0 (U42): the save result's closed_topics — only when this event added a decision (its changes.decisions after
    drop_repeats, so a save whose decisions were all repeats has none) and live_groups(s) has a group. groups: "<label>: <note>"
    (the note cut to 79 chars + "…" past 80, the bare label when empty), the latest closed first (the reverse of the
    closed_groups order, which is the fold order of the close events), at most 20; the rest are counted at the end of hint."""
    groups = live_groups(s)
    if not (ev.get("changes") or {}).get("decisions") or not groups:
        return {}
    lines = []
    for g in reversed(groups):
        note = str(g.get("note") or "").strip()
        if len(note) > CLOSED_TOPICS_NOTE:
            note = note[:CLOSED_TOPICS_NOTE - 1] + "…"
        lines.append(f"{g['label']}: {note}" if note else g["label"])
    rest = len(lines) - CLOSED_TOPICS_MAX
    hint = CLOSED_TOPICS_HINT + (f" 그 밖의 묶음 {rest}개는 show --closed." if rest > 0 else "")
    return {"closed_topics": {"hint": hint, "groups": lines[:CLOSED_TOPICS_MAX]}}


def reopened_artifacts(g, s):
    """2.30.0: paths a group closed that are no longer closed under it, by where they are now: (open — recorded again and in
    the artifacts section, {path: other label} — recorded again and then closed in another group, moved or gone)."""
    now = {a["path"]: a for a in s["artifacts"]}
    left = [p for p in g.get("artifacts") or [] if not (p in now and now[p].get("closed") == g["label"])]
    return ([p for p in left if p in now and not now[p].get("closed")],
            {p: now[p]["closed"] for p in left if p in now and now[p].get("closed")}, [p for p in left if p not in now])


def close_hint(events, s):
    """2.30.0 (U28, M19 test "C 2안"): the [Worklog 닫기 후보] line of SessionStart·use·show, or None. Candidates = the open
    decisions (not Map:) made after the last REQUEST before the last RESULT/CHECKPOINT, up to it; None when there is none or
    a close came after that event. Events are taken in time order (as fold), the same as append order without save --ts.
    The range lists runs of consecutive numbers ("D2–D4", "D2, D4", "D2–D3, D5"); the count is the number of candidates."""
    opens = [x for x in open_decisions(s) if not is_map(x)]
    if not opens:
        return None
    evs = [events[i] for i in time_order(events)]
    last = next((i for i in range(len(evs) - 1, -1, -1) if evs[i].get("type") in ("RESULT", "CHECKPOINT")), None)
    if last is None or any((e.get("changes") or {}).get("decisions_close") for e in evs[last + 1:]):
        return None
    req = next((i for i in range(last - 1, -1, -1) if evs[i].get("type") == "REQUEST"), -1)
    seg = {evs[i].get("id") for i in range(req + 1, last + 1)}
    cand = [x for x in opens if x.get("event") in seg]
    if not cand:
        return None
    runs = []  # consecutive numbers as one run: D2·D3·D5 → "D2–D3, D5", so a Map:/closed/replaced id between is not named
    for x in sorted(cand, key=lambda x: d_num(x["id"])):
        if runs and d_num(x["id"]) == d_num(runs[-1][-1]) + 1:
            runs[-1].append(x["id"])
        else:
            runs.append([x["id"]])
    rng = ", ".join(r[0] if len(r) == 1 else f"{r[0]}–{r[-1]}" for r in runs)
    return (f"[Worklog 닫기 후보] 마지막 결과 {evs[last].get('id')}까지의 하위 작업 결정 {rng}({len(cand)}건)이 아직 열려 있다. "
            f"그 하위 작업이 끝났으면 다른 일을 하기 전에 \"{rng}({len(cand)}건)을 <라벨>로 닫을까요? 계속 쓰는 결정은 뺍니다\"를 먼저 묻는다(작업 전체를 완료하라는 요청이면 완료 save를 먼저 한다).")


def open_decisions(s):
    return [d for d in s["decisions"] if not d.get("closed")]


GROUPS_HEAD = "## 닫힌 묶음(끝난 하위 작업) — 전문은 show --closed <label>"  # state.md only (2.38.0)
# 2.38.0 (U39): the closed groups section of SessionStart·use·show — always these two lines, {n} = live_groups count: the
# heading, then a line telling the model that closed decisions still hold and to look them up before answering or deciding
# again. One list element in render, so nothing splits it and every size counts both lines. The group lines stay in
# state.md (GROUPS_HEAD) and show --closed.
CLOSED_FOLDED = ("## 닫힌 묶음(끝난 하위 작업) — {n}묶음. 목록은 show --closed, 내용은 show --closed <label>\n"
                 "- 닫힌 결정도 효력이 있다. 정한 적이 있는지 답하거나 다시 정하기 전에, 묻지 말고 show --closed로 주제 목록을 보고 맞는 묶음을 연다")


def closed_arts_line(shut):
    """2.30.0 (B10): closed artifacts stay in state.json, one line in the artifacts section."""
    folders = {os.path.dirname(a["path"]) or "." for a in shut}
    return f"- 닫힘: 폴더 {len(folders)}개·산출물 {len(shut)}개 → show --closed"


def artifact_section(s, grades=None):
    """The artifacts section of render as (heading, lines, open count, closed count), or None when the work has no artifact.
    2.37.0: taken out of render (same text) so the show limit can fold it and show --folded can list it. 2.38.0 (U41): grades
    (artifact_grades, use·show only) adds one line per graded artifact under the folder lines, before the closed line;
    without grades (state.md) the text is that of 2.37.0."""
    arts = [a for a in s["artifacts"] if not a.get("closed")]
    shut = [a for a in s["artifacts"] if a.get("closed")]
    if len(arts) > ART_MAX:  # 긴 작업: 폴더별 개수와 최근 사건만. 전체 목록은 state.json
        groups = {}
        for a in arts:
            g = groups.setdefault(os.path.dirname(a["path"]) or ".", {"n": 0, "event": ""})
            g["n"] += 1
            g["event"] = max(g["event"], a["event"])
        head = f"## 산출물 — {len(arts)}개, 폴더별 요약(전체 목록·해시는 state.json)"
        lines = [f"- {folder}/ · {g['n']}개 · 최근 {g['event']}" for folder, g in groups.items()]
        if grades:  # merged count > ART_MAX implies len(arts) > ART_MAX, so grades only ever join the folder summary
            lines += [f"- [{r['grade']}] {r['path']}" + (f" ← {', '.join(r['why'])}" if r["why"] else "") for r in grades["rows"]]
    elif arts or shut:
        head, lines = "## 산출물", [f"- {a['path']} sha256:{a['sha256'][:12]} ({a['event']})" for a in arts]
    else:
        return None
    if shut:
        lines.append(closed_arts_line(shut))
    return head, lines, len(arts), len(shut)


# 2.38.0 (U41): an artifact name in a text. Before it no letter (Hangul and other Unicode letters too), digit, + or path
# character (so a.md is not found inside 한글a.md, nor docs/a.md inside x/docs/a.md); after it no ASCII letter, digit, _ - + / \
# and no ".<letter or digit>" (a.md is not found in a.mdx, a.md.bak or a.md+backup, but is in "a.md를" and "a.md.").
NAME_BEFORE, NAME_AFTER = r"(?<![\w.~/\\+-])", r"(?![A-Za-z0-9_+/\\-]|\.[A-Za-z0-9])"


def project_text(d):
    """The whole project.md ("" without one) — what artifact_grades reads (the injection shows at most PROJECT_MAX of it)."""
    pm = d / "project.md"
    return pm.read_text(encoding="utf-8", errors="replace") if pm.is_file() else ""


def ev_num(eid):
    """2.38.0 (U41): E0304 → 304 (0 for anything else) — the event part of an artifact's recency."""
    return int(eid[1:]) if isinstance(eid, str) and re.fullmatch(r"E[0-9]+", eid, re.ASCII) else 0


def artifact_grades(s, root, project=""):
    """2.38.0 (U41): the graded open artifacts of the SessionStart artifacts section and of use·show, or None when the open
    artifacts — counting the spellings of one file (path_key: b.md, ./b.md and the absolute path) once — are ART_MAX or fewer.
    Grades, the first that fits, one per file: 기준 = named in project.md or in an open Map: decision; 진행 = named in waiting,
    an open·deferred task (text or done_when) or the next action; 최근 = the RECENT_ARTS most recently recorded of the rest.
    Recency = the number of the event that last recorded the file (its artifact's event: E0304), then the place in the
    artifacts list (later is more recent); the file's line shows the spelling recorded last by that order. A name is found
    ① as a recorded spelling of the file (or its root-relative or absolute form), ② as its file name with an extension, only
    when no other open file has that name, or ③ as "<folder…>/<file name>" (a leading "./" dropped) whose components are the
    last components of the file's real path, only when no other open file's real path ends so (shared/STATE.md is
    …/worklog-control/shared/STATE.md; x/docs/a.md is not …/docs/a.md). ② and ③ never look for a name whose last component
    has no extension (STATE, INDEX, notes/STATE), nor ① for a spelling that is only such a name, without a folder (the bare word STATE; a root-level STATE written by its absolute
    path, or as ./STATE once it is recorded as ./STATE, is matched by ①). A name must not run on into a longer path or name (NAME_BEFORE, NAME_AFTER). Computed on every
    call; nothing is stored. {"n": merged open count, "rows": [{"grade", "path", "art", "why": [P2, D13, 대기, T16, 다음 행동]}]
    by grade then recency (oldest first), "count": {grade: number}}."""
    files = {}
    for i, a in enumerate(x for x in s["artifacts"] if not x.get("closed")):
        f = files.setdefault(path_key(root, a["path"]), {"spell": [], "recent": (-1, -1)})
        f["spell"].append(a["path"])
        if (ev_num(a.get("event")), i) > f["recent"]:
            f["art"], f["recent"] = a, (ev_num(a.get("event")), i)
    if len(files) <= ART_MAX:
        return None
    named, tails = {}, {}
    for k, f in files.items():
        full = {p for p in f["spell"]} | {os.path.normpath(os.path.join(str(root), p)) for p in f["spell"]} | {k}
        try:
            rel = os.path.relpath(k, os.path.realpath(str(root)))
        except ValueError:  # another drive (Windows)
            rel = ".."
        if not rel.startswith(".."):
            full.add(rel)
        f["full"] = {p for p in full if "/" in p or os.path.splitext(p)[1]}  # the bare word STATE is not looked for; ./STATE and absolute forms are
        f["names"] = {n for n in (os.path.basename(p) for p in f["spell"]) if os.path.splitext(n)[1] and os.path.splitext(n)[0]}
        for n in f["names"]:
            named.setdefault(n, set()).add(k)
        parts = [x for x in k.replace("\\", "/").split("/") if x]
        f["tails"] = set()
        if parts and os.path.splitext(parts[-1])[1] and os.path.splitext(parts[-1])[0]:
            for j in range(len(parts) - 2, -1, -1):  # folder/name, then longer, up to the whole path without its first "/"
                t = "/".join(parts[j:])
                f["tails"] |= {t, "./" + t}
                tails.setdefault(t, set()).add(k)
    by_p = re.compile(r"^\s*(?:[-*]\s*)?\[(P\d+)\]")
    base = [(m.group(1) if m else "project.md", line) for line in project.splitlines() for m in (by_p.match(line),) if line.strip()]
    base += [(x["id"], str(x["text"])) for x in open_decisions(s) if is_map(x)]
    prog = [("대기", str(w)) for w in s["waiting"]]
    prog += [(t["id"], f"{t['text']} {t.get('done_when') or ''}") for t in s.get("tasks") or [] if t["status"] in TASK_OPEN]
    prog += [("다음 행동", str(s["next_action"]))] if s["next_action"] else []
    pats = {}

    def found(f, text):
        if not any(n in text for n in f["names"] | {os.path.basename(p) for p in f["full"]}):
            return False  # every way to name the file ends in one of these
        keys = [p for p in f["full"] if p in text] + [n for n in f["names"] if len(named[n]) == 1 and n in text]
        keys += [t for t in f["tails"] if len(tails[t[2:] if t.startswith("./") else t]) == 1 and t in text]
        return any((pats.get(p) or pats.setdefault(p, re.compile(NAME_BEFORE + re.escape(p) + NAME_AFTER))).search(text) for p in keys)

    def why(f, src):
        return list(dict.fromkeys(r for r, text in src if found(f, text)))

    order = sorted(files.values(), key=lambda f: f["recent"])
    for f in order:
        f["why"] = why(f, base)
        f["grade"] = "기준" if f["why"] else None
        if not f["grade"]:
            f["why"] = why(f, prog)
            f["grade"] = "진행" if f["why"] else None
    for f in [f for f in reversed(order) if not f["grade"]][:RECENT_ARTS]:
        f["grade"] = "최근"
    rows = [{"grade": g, "path": f["art"]["path"], "art": f["art"], "why": f["why"]}
            for g in ("기준", "진행", "최근") for f in order if f["grade"] == g]
    return {"n": len(files), "rows": rows, "count": {g: sum(1 for r in rows if r["grade"] == g) for g in ("기준", "진행", "최근")}}


def inject_artifact_section(s, grades, base_only=False):
    """2.38.0 (U41): the SessionStart artifacts section over ART_MAX, as artifact_section's tuple. The graded lines with hash and
    event, then the closed line; base_only (safety net step 3) keeps only the [기준] lines (no closed line), or None without one."""
    c = grades["count"]
    rows = [r for r in grades["rows"] if r["grade"] == "기준" or not base_only]
    if base_only and not rows:
        return None
    shut = [a for a in s["artifacts"] if a.get("closed")]
    head = (f"## 산출물 — 열린 {grades['n']}개 중 기준 {c['기준']}개만 표시, 나머지는 show" if base_only else
            f"## 산출물 — 열린 {grades['n']}개 중 {len(rows)}개 표시(기준 {c['기준']} · 진행 {c['진행']} · 최근 {c['최근']}), 나머지는 show")
    lines = [f"- [{r['grade']}] {r['path']} sha256:{r['art']['sha256'][:12]} ({r['art']['event']})" for r in rows]
    if shut and not base_only:
        lines.append(closed_arts_line(shut))
    return head, lines, grades["n"], len(shut)


def render(s, wid, title, keep=None, artifacts=True, ended_tasks=True, folds=None, group_lines=True, grades=None, arts=None):
    """state.md (and the state part of show, use and SessionStart). 2.30.0 (U28): only open decisions are listed; closed groups
    are one line each. 2.38.0 (U39): group_lines=False (show·use·SessionStart) puts the CLOSED_FOLDED lines (two, always together) in place
    of the group lines; state.md (project, projection_ok) keeps the default, so its bytes do not change. keep/artifacts are the SessionStart safety net only (B5): keep = the most recent open decisions kept
    (Map: decisions always stay), artifacts=False leaves the artifacts section out. 2.35.0: the '## 할 일' section before
    '## 대기', only when the work has a task; ended_tasks=False (safety net) folds its done·cancelled lines into a count.
    2.37.0 (U36): folds = the show limit only (show_state): {"note": the [Worklog 생략] line under the title, "artifacts": the
    one line left under that section's heading (with a count) in place of its lines}; keep is shared. (2.38.0: no "groups".)
    2.38.0 (U41): grades (use·show) adds the graded lines to the artifacts section (artifact_section); arts (SessionStart) is
    the section tuple to print in its place (inject_artifact_section). state.md passes neither."""
    folds = folds or {}
    by = s["updated_by"] or {}
    out = [f"# Worklog 현재 상태 — {wid} · {title} (seq {s['seq']}, {s['updated_at']}, {by.get('tool')}:{by.get('session_id')})", "",
           f"최초 목표(원문): {s['goal'] or '(미정)'}"]
    live = open_decisions(s)
    scope = [d for d in live if not is_map(d)]
    if scope:
        last = scope[-1]
        out.append(f"현재 범위(최신 결정): {last['id']}: {last['text']}")
    out += ["※ 최초 목표의 값이 이후에 바뀌었다면 아래 '유효 결정'이 우선한다. replaces로 기록된 변경은 충돌이 아니다.",
            f"상태: {s['status']}", ""]
    maps = [d for d in live if is_map(d)]
    if maps:  # 2.23.0: Map 결정은 결정 목록 위에도 따로 보인다. 목록에서 빼지 않으며, 없으면 절도 없다(기존 state.md와 바이트 동일)
        out += ["## 안내 — 먼저 볼 것(Map: 결정)"] + [decision_line(d) for d in maps] + [""]
    if keep is not None:  # safety net: the oldest open decisions go first, Map: decisions are protected
        kept = {d["id"] for d in scope[-keep:]} if keep else set()
        live = [d for d in live if is_map(d) or d["id"] in kept]
    out += [f"## 유효 결정 — {TAG_LEGEND}"]
    out += [decision_line(d) for d in live] or ["- (없음)"]
    groups = live_groups(s)
    if groups and not group_lines:
        out += ["", CLOSED_FOLDED.format(n=len(groups))]
    elif groups:
        out += ["", GROUPS_HEAD] + [group_line(g, s) for g in groups]
    out += ["", "## 유지 제약 — [U] 제약은 사용자가 바꾸기 전까지, [M] 제약은 모델이 사유를 적고 해제할 때까지 유지"]
    out += [f"- {c['id']}: {c['text']}{tag(c)}" for c in s["constraints"]] or ["- (없음)"]
    out += task_section(s, ended_tasks)
    out += ["", "## 대기"] + ([f"- {w}" for w in s["waiting"]] or ["- (없음)"])
    out += ["", f"## 다음 행동", s["next_action"] or "(미정)"]
    sec = (arts or artifact_section(s, grades)) if artifacts else None
    if sec and folds.get("artifacts"):
        out += ["", f"## 산출물 — 열린 {sec[2]}개" + (f"·닫힘 {sec[3]}개" if sec[3] else ""), folds["artifacts"]]
    elif sec:
        out += ["", sec[0]] + sec[1]
    if s["superseded"] or s["removed_constraints"]:
        out += ["", f"대체된 결정 {len(s['superseded'])}개·해제된 제약 {len(s['removed_constraints'])}개는 events.jsonl에 보존."]
    if folds.get("note"):
        out[1:1] = [folds["note"]]
    return "\n".join(out) + "\n"


def project(wd, state, wid, title):
    write_atomic(wd / "state.json", json.dumps(state, ensure_ascii=False, indent=1) + "\n")
    write_atomic(wd / "state.md", render(state, wid, title))


def projection_ok(wd, state, wid, title, events):
    """(state.json ok, state.md ok). A work without events may have no projection yet."""
    def same(name, want, parse):
        try:
            return parse((wd / name).read_text(encoding="utf-8")) == want
        except FileNotFoundError:
            return not events
        except (OSError, ValueError):
            return False
    return same("state.json", state, json.loads), same("state.md", render(state, wid, title), str)


def commit(d, index, wid, ev):
    """Inside locked(d): append → reread → rebuild projection → compare → index update. Returns the new state."""
    wd = work_dir(d, wid)
    wd.mkdir(parents=True, exist_ok=True)
    fold(read_events(wd)[0] + [ev])  # 2.28.0 (U19): time order can put ev before others; a ledger that would not fold is refused before the append
    line = json.dumps(ev, ensure_ascii=False, separators=(",", ":")).encode()
    with open(wd / "events.jsonl", "ab") as f:
        f.write(line + b"\n")
        f.flush()
        os.fsync(f.fileno())
    reread, _ = read_events(wd)
    if reread[-1] != json.loads(line):
        raise Reject("저장한 사건을 다시 읽은 값이 다릅니다. 사용자에게 보고하세요.")
    rebuilt, _ = fold(reread)
    project(wd, rebuilt, wid, index["works"][wid]["title"])
    if json.loads((wd / "state.json").read_text()) != rebuilt or rebuilt["seq"] != ev["seq"]:
        raise Reject("현재 상태 파일 대조 실패(원장은 저장됨). `wl.py show`로 복원하세요.")
    index["works"][wid].update(updated_at=ev["at"], last_seq=ev["seq"], status=rebuilt["status"])
    write_index(d, index)
    return rebuilt


def read_writer(path):
    """writer.json (last writer, information only) or None when absent or unreadable."""
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def new_event(events, prev, kind, tool, sid, summary, quote, refs, changes):
    return {"v": 1, "seq": len(events) + 1, "id": f"E{len(events) + 1:04d}", "type": kind, "at": now(),
            "tool": tool, "session_id": sid, "summary": summary, "quote": quote,
            "refs": refs, "changes": changes, "prev": prev, "core": VERSION}


# --- 저장 ---

def validate(p, root, state):
    if not isinstance(p, dict):
        raise Reject("입력은 JSON 객체여야 합니다. `wl.py help` 참고.")
    unknown = set(p) - {"work", "type", "summary", "quote", "goal", "decisions", "constraints", "constraints_remove",
                        "waiting", "next_action", "status", "artifacts", "artifacts_moved", "artifacts_gone", "check", "refs", "takeover",
                        "occurred_at", "source", "tasks"}
    if unknown:
        raise Reject(f"알 수 없는 필드: {sorted(unknown)}. `wl.py help` 참고.")
    if p.get("type") not in TYPES:
        raise Reject(f"type은 {TYPES} 중 하나여야 합니다.")
    if not isinstance(p.get("summary"), str) or not p["summary"].strip():
        raise Reject("summary가 필요합니다(문자열).")
    for key in ("quote", "goal", "next_action", "takeover"):
        if p.get(key) is not None and not isinstance(p[key], str):
            raise Reject(f"{key}는 문자열이어야 합니다.")
    for key in ("constraints", "waiting"):
        if key in p and (not isinstance(p[key], list) or not all(isinstance(x, str) for x in p[key])):
            raise Reject(f'{key}는 문자열 목록이어야 합니다. 예: ["알림 등록 금지"]')
    remove = p.get("constraints_remove")
    if remove is not None and (not isinstance(remove, dict) or not all(isinstance(v, str) for v in remove.values())):
        raise Reject('constraints_remove는 {"C2": "해제 근거"}처럼 문자열 값을 가진 객체여야 합니다.')
    if "check" in p and (not isinstance(p["check"], dict) or not all(isinstance(v, str) for v in p["check"].values())):
        raise Reject('check는 {"D1": "\'본문 인용\'"}처럼 문자열 값을 가진 객체여야 합니다.')
    arts_in = p.get("artifacts", [])
    if not isinstance(arts_in, list) or any(not isinstance(a, dict) or not isinstance(a.get("path"), str) for a in arts_in):
        raise Reject('artifacts는 [{"path": "note-guide.md"}] 형식이어야 합니다.')
    # 제약 해제 권한은 출처별: [사용자] 제약은 사용자 출처 사건 + quote, [모델] 제약은 사유만으로 (모르는 ID는 apply가 거부)
    sources = {x["id"]: x.get("source", "user") for x in state["constraints"]}
    user_removed = [cid for cid in (remove or {}) if sources.get(cid, "user") == "user"]
    if user_removed and p["type"] not in REMOVE_TYPES:
        raise Reject(f"사용자 제약 {user_removed}의 해제는 사용자가 바꾼 경우에만 합니다. type을 {sorted(REMOVE_TYPES)} 중 하나로, "
                     "quote에 해제를 말한 사용자 원문을 넣으세요. 같은 제약이 다시 들어오는 것은 자동으로 무시되므로 해제할 필요가 없습니다.")
    needs_quote = p["type"] in USER_TYPES or p.get("goal") or user_removed or p.get("takeover")
    if needs_quote and not str(p.get("quote") or "").strip():
        raise Reject("이 저장에는 사용자 원문 일부 quote가 필요합니다.")
    refs = p.get("refs", [])
    if not isinstance(refs, list) or any(not isinstance(r, dict) or not all(isinstance(v, str) for v in r.values()) for r in refs):
        raise Reject('refs는 [{"kind": "block", "id": "B03"}]처럼 문자열 값만 가진 객체 목록입니다.')
    if any("occurred_at" in r for r in refs):  # 2.28.0 (U20): the sort reads it, so only the checked `save --ts` writes it
        raise Reject("refs의 occurred_at은 save --ts <YYYY-MM-DDTHH:MM:SSZ>로만 넣습니다.")
    if "status" in p and p["status"] not in STATUSES:
        raise Reject(f"status는 {STATUSES} 중 하나여야 합니다.")
    decisions = p.get("decisions", [])
    if not isinstance(decisions, list) or any(
            not isinstance(x, dict) or not isinstance(x.get("text"), str) or not x["text"]
            or (x.get("replaces") is not None and not isinstance(x["replaces"], str)) for x in decisions):
        raise Reject('decisions는 [{"text": "...", "replaces": "D1"}] 형식입니다(text·replaces는 문자열).')
    if any(x.get("source") not in (None, "model") for x in decisions):
        raise Reject('decisions의 source는 "model"만 쓸 수 있습니다(모델 제안 표시). 사용자 결정은 type REQUEST/APPROVAL/D_USER로 저장합니다.')
    if not all(x for x in p.get("constraints", [])):
        raise Reject("constraints에 빈 문자열이 있습니다.")
    moved_in = p.get("artifacts_moved")
    if moved_in is not None and (not isinstance(moved_in, dict) or not all(isinstance(k, str) and k and isinstance(v, str) and v
                                                                           for k, v in moved_in.items())):
        raise Reject('artifacts_moved는 {"옛 경로": "새 경로"}처럼 문자열 값을 가진 객체여야 합니다.')
    gone_in = p.get("artifacts_gone")
    if gone_in is not None and (not isinstance(gone_in, list) or any(not isinstance(g, dict) or set(g) - {"path", "reason"}
                                                                    or not isinstance(g.get("path"), str) or not g["path"]
                                                                    or not isinstance(g.get("reason", ""), str) for g in gone_in)):
        raise Reject('artifacts_gone은 [{"path": "기록된 경로", "reason": "지운 이유 한 구절"}] 형식이어야 합니다.')
    task_input(p)  # 2.35.0: shape only here (numbers, references and cycles: apply_tasks strict, in cmd_save)
    empty = [g["path"] for g in gone_in or [] if not str(g.get("reason") or "").strip()]
    if empty:
        raise Reject(f"artifacts_gone: reason이 비어 있습니다: {empty}. 사용자가 지웠다고 확인한 내용을 한 구절로 적으세요.")
    arts, bodies = [], []
    for a in arts_in:
        path = (Path(root) / a.get("path", "")).resolve()
        if not path.is_file():
            raise Reject(f"산출물 파일이 없습니다: {a.get('path')}")
        data = path.read_bytes()  # 한 번만 읽어 해시와 check 대조에 같은 바이트를 쓴다
        arts.append({"path": a["path"], "sha256": sha(data)})
        try:  # 그림·압축 파일 같은 비텍스트 산출물은 해시만 남기고 인용 대조에서 뺀다
            if b"\x00" not in data:
                bodies.append(norm(data.decode("utf-8")))
        except UnicodeDecodeError:
            pass
    return arts, bodies


def moves_problem(mapping, paths):
    """Reject an artifacts_moved mapping {old: new} that cannot be applied at once to the recorded paths: an old path that is
    not recorded, a new path equal to its old one, two moves to one path, a new path that is a recorded artifact which is not
    moved itself (it would be dropped), or a cycle (a→b, b→a: a swap is two moves through a third name, not one save)."""
    have = set(paths)
    for old, new in mapping.items():
        if old not in have:
            raise Reject(f"artifacts_moved: 산출물 목록에 없는 경로입니다: {old}. 현재: {sorted(have)}")
        if old == new:
            raise Reject(f"artifacts_moved: 옛 경로와 새 경로가 같습니다: {old}")
    targets = list(mapping.values())
    dup = sorted({t for t in targets if targets.count(t) > 1})
    if dup:
        raise Reject(f"artifacts_moved: 새 경로가 겹칩니다: {dup}")
    kept = sorted(t for t in targets if t in have and t not in mapping)
    if kept:
        raise Reject(f"artifacts_moved: 새 경로가 옮기지 않는 기존 산출물과 같습니다: {kept}")
    for start in mapping:
        cur, seen = start, set()
        while cur in mapping and cur not in seen:
            seen.add(cur)
            cur = mapping[cur]
        if cur == start:
            raise Reject(f"artifacts_moved: 이동이 순환합니다({start}에서 시작). 맞바꾸기는 한 save에 넣지 않는다.")


def moved_artifacts(p, root, state):
    """save input artifacts_moved {"old": "new"} → changes.artifacts_moved {"old": {"path": new, "sha256": hash of the new file}}
    (2.26.0). The old path must be a recorded artifact and the new file must exist; no check quote is asked for a move."""
    mapping, out = p.get("artifacts_moved") or {}, {}
    moves_problem(mapping, [x["path"] for x in state["artifacts"]])
    for old, new in mapping.items():
        path = (Path(root) / new).resolve()
        if not path.is_file():
            raise Reject(f"artifacts_moved: 새 경로의 파일이 없습니다: {new}")
        out[old] = {"path": new, "sha256": sha(path.read_bytes())}
    return out


def path_key(root, path):
    """One file's key for comparing artifact paths (2.27.0, N03): the project-based real path, so b.md, ./b.md and the absolute
    path are one file. Only for comparing; the recorded spelling is not changed."""
    return os.path.realpath(os.path.join(str(root), path))


def gone_artifacts(p, root, state):
    """save input artifacts_gone [{"path", "reason"}] → changes.artifacts_gone (2.27.0, U12 B′): recorded files the user confirmed
    deleted for good. Paths are compared by path_key (N03): each must be a recorded artifact and appear once, and a file this
    save also records or moves is refused. The change names the recorded artifact's own spelling (what apply removes). The file
    may still be on disk (the user's word is the evidence)."""
    key = lambda x: path_key(root, x)
    have = {}
    for x in state["artifacts"]:
        have.setdefault(key(x["path"]), []).append(x["path"])
    gone, keys = [], []
    for g in p.get("artifacts_gone") or []:
        k = key(g["path"])
        if k not in have:
            raise Reject(f"artifacts_gone: 산출물 목록에 없는 경로입니다: {g['path']}. 현재: {sorted(x['path'] for x in state['artifacts'])}")
        keys.append(k)
        gone += [{"path": path, "reason": g["reason"].strip()} for path in have[k]]
    dup = sorted({g["path"] for g, k in zip(p.get("artifacts_gone") or [], keys) if keys.count(k) > 1})
    if dup:
        raise Reject(f"artifacts_gone: 같은 경로가 두 번 있습니다: {dup}")
    moved = p.get("artifacts_moved") or {}
    others = {key(x) for x in list(moved) + list(moved.values()) + [a["path"] for a in p.get("artifacts", [])]}
    both = sorted(g["path"] for g, k in zip(p.get("artifacts_gone") or [], keys) if k in others)
    if both:
        raise Reject(f"artifacts_gone: 같은 save의 artifacts·artifacts_moved에도 있는 경로입니다: {both}")
    return gone


def gone_list(events, state, root):
    """verify (2.27.0): ["path(Eid)"] of artifacts recorded as gone (Eid = the event that recorded it), except a path recorded
    again afterwards."""
    key = lambda x: path_key(root, x)  # N03: ./b.md or the absolute path recorded again after b.md went is the same file
    live, out = {key(a["path"]) for a in state["artifacts"]}, {}
    for ev in events:
        for g in (ev.get("changes") or {}).get("artifacts_gone") or []:
            out[key(g["path"])] = f"{g['path']}({ev['id']})"
    return [v for path, v in out.items() if path not in live]


SOURCE_TAG = re.compile(r"^(?:\s*\[(?:사용자|모델|U|M)\]\s*)+|(?:\s*\[(?:사용자|모델|U|M)\]\s*)+$")  # 2.30.0: [U]/[M] too


def strip_source_tag(text):
    """F6: the core adds the source tag itself; literal tags at either end of a decision/constraint text are dropped — [U]/[M]
    (2.30.0) and the older [사용자]/[모델]."""
    return SOURCE_TAG.sub("", text).strip()


def drop_repeats(changes, state):
    """save (2.26.1, from cmd_save): strip source tags from changes["constraints"]/["decisions"] (F6: the core adds them), refuse
    an empty text, and drop items whose text the state already has (or an earlier item of this save has; a decision with
    replaces is kept). Changes `changes` (and its decision items) in place and returns the dropped items. No disk, no lock."""
    ignored = []
    if "constraints" in changes:  # F6: 출처 태그는 코어가 붙인다
        changes["constraints"] = [strip_source_tag(t) for t in changes["constraints"]]
        if any(not t for t in changes["constraints"]):
            raise Reject("제약 내용이 비어 있습니다(출처 태그 [U]/[M]는 코어가 붙이므로 글자에 쓰지 않는다).")
        have = {norm(x["text"]) for x in state["constraints"]}
        keep = []
        for t in changes["constraints"]:
            (ignored if norm(t) in have else keep).append(t)
            have.add(norm(t))
        changes["constraints"] = keep
    if "decisions" in changes:
        for item in changes["decisions"]:
            item["text"] = strip_source_tag(item["text"])
            if not item["text"]:
                raise Reject("결정 내용이 비어 있습니다(출처 태그 [U]/[M]는 코어가 붙이므로 글자에 쓰지 않는다).")
        have = {norm(x["text"]) for x in state["decisions"]}
        keep = []
        for item in changes["decisions"]:
            (ignored if not item.get("replaces") and norm(item["text"]) in have else keep).append(item)
            have.add(norm(item["text"]))
        changes["decisions"] = keep
    return ignored


def check_quotes(p, arts, bodies, state):
    """save (2.26.1, from cmd_save): match p["check"] against the artifacts. state = the state after this save; arts/bodies from
    validate(). Text artifacts: every valid decision·constraint needs a quote from a body or "미반영: <이유>"; non-text only:
    check is optional and takes only 미반영. Returns (need: the checked ids, unreflected, self_quoted) or raises Reject (same
    texts and order as before). No disk, no lock."""
    unreflected, self_quoted = [], []
    rules = open_decisions(state) + state["constraints"]  # 2.30.0 (U28 B3): closed decisions need no check
    check = p.get("check") or {}
    if arts and bodies:  # 텍스트 산출물: 모든 유효 결정·제약이 본문에 인용으로 있거나 "미반영: 이유"여야 한다
        need = [x["id"] for x in rules]
        missing = [i for i in need if not str(check.get(i) or "").strip()]
        if missing:
            raise Reject(f"산출물 대조 누락: {missing}. 각 결정·제약마다 산출물 본문의 인용('...') 또는 \"미반영: 이유\"를 check에 적으세요. "
                         f"현재 목록: " + "; ".join(f"{x['id']}={x['text']}" for x in rules))
    elif arts:  # 비텍스트 산출물만: 인용할 본문이 없으므로 check는 선택이고 미반영만 받는다
        need = [i for i in check if i in {x["id"] for x in rules}]
    else:
        need = []
    texts = {x["id"]: norm(x["text"]) for x in rules}
    for i in need:
        value = norm(check[i])
        if value.startswith("미반영:"):
            if not value[len("미반영:"):].strip():
                raise Reject(f"check {i}의 미반영 이유가 비어 있습니다. \"미반영: <이유>\"로 적으세요.")
            unreflected.append(i)
            continue
        if not bodies:
            raise Reject(f"check {i}: 산출물이 모두 비텍스트(그림·압축 등)라 인용할 본문이 없습니다. \"미반영: 이유\"로 적거나 check를 생략하세요.")
        m = QUOTE.search(value)
        quote = norm(next(g for g in m.groups() if g) if m else value)
        if len(quote) < MIN_QUOTE:
            raise Reject(f"check {i}의 인용이 너무 짧습니다({MIN_QUOTE}자 이상): '{quote}'. 산출물 본문의 문장을 더 길게 인용하세요.")
        if not any(quote in b for b in bodies):
            raise Reject(f"check {i}의 인용이 산출물에 없습니다: '{quote}'. 산출물 본문에 그대로 있는 문장을 따옴표로 인용하거나, "
                         "본문에 넣지 않았다면 \"미반영: 이유\"로 적으세요.")
        if quote == texts[i] or quote.rstrip(".") == texts[i].rstrip("."):  # 규칙 문장을 본문에 써 넣고 그대로 인용한 것: 증거가 아니다
            self_quoted.append(i)
    return need, unreflected, self_quoted


TS_FORMAT = "--ts 형식: YYYY-MM-DDTHH:MM:SSZ(UTC)"


def import_ts(value):
    """2.28.0 (U20): the checked `save --ts` value (None without it). Only now()'s UTC form, a real date, not after now: an
    imported event later than the save would sort after events appended after it, e.g. after an archive that then reports a
    status the ledger does not have."""
    if value is None:
        return None
    try:
        at = datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        raise Reject(TS_FORMAT)
    if not STAMP.fullmatch(value):
        raise Reject(TS_FORMAT)
    if at > datetime.datetime.now(datetime.timezone.utc):
        raise Reject(f"--ts가 미래 시각입니다({value}, 지금 {now()}). 가져오는 사건이 실제로 일어난 UTC 시각을 넣으세요.")
    return value


def refuse_stale_save(sess, wid, events, p, tool, sid, how):
    """save, before anything is written: refuse when this session has not read the work's latest record (freshness), or
    repeats the last event of its own (same tool·session·type·summary: memory rewound while the ledger was not)."""
    # 신선도: 이 세션이 이 작업에서 마지막으로 본 seq 뒤에 다른 저장이 있으면 거부(읽기 전 쓰기 방지)
    seen = (sess or {}).get("last_seen", {}).get(wid)
    if seen is None and events:
        raise Reject(f"show 먼저 실행하세요(작업 {wid}). 이 세션은 아직 이 작업의 현재 기록을 읽지 않았습니다." + call_note(tool, sid, how))
    if seen is not None and seen < len(events):
        raise Reject(f"기록이 바뀌었습니다(seq {seen}→{len(events)}). show 후 다시 저장하세요." + call_note(tool, sid, how))
    # 같은 세션이 직전 사건과 같은 내용을 다시 저장하면 거부: 되감기(rewind) 뒤 기억만 되돌아간 경우(신선도 검사는 통과한다)
    last = events[-1] if events else None
    if last and (last.get("tool"), last.get("session_id"), last.get("type")) == (tool, sid, p["type"]) \
            and norm(last.get("summary") or "") == norm(p["summary"]):
        raise Reject(f"직전 사건 {last['id']}와 같은 세션·같은 summary입니다. 되감기(rewind) 뒤라면 show로 현재 기록을 확인하고, "
                     "이미 저장됐으면 skip하세요. 새 내용이면 summary를 바꿔 저장하세요.")


def save_changes(p, root, state, events, title, arts):
    """save: the event's changes from the validated input p — goal (prefix stripped; the title on a first save without one),
    decisions·constraints without repeats (drop_repeats), artifacts, artifacts_moved, artifacts_gone. Returns (changes,
    the dropped repeats)."""
    changes = {k: p[k] for k in ("goal", "decisions", "constraints", "constraints_remove", "waiting",
                                 "next_action", "status") if k in p}
    if changes.get("goal"):  # "새 작업: 제목" 명령문이 그대로 목표가 되지 않게
        changes["goal"] = NEW_WORK_PREFIX.sub("", changes["goal"]).strip() or changes["goal"]
    elif not events and "goal" not in changes:  # 첫 저장에 목표가 없으면 작업 제목
        changes["goal"] = title
    ignored = drop_repeats(changes, state)
    if arts:
        changes["artifacts"] = arts
    moved = moved_artifacts(p, root, state)
    if moved:
        changes["artifacts_moved"] = moved
    gone = gone_artifacts(p, root, state)
    if gone:
        changes["artifacts_gone"] = gone
    tasks = task_input(p)
    if tasks:  # 2.35.0: [] or no tasks → no key, so the event is as before
        changes["tasks"] = tasks
    return changes, ignored


def rule_lines(items):
    """Decisions or constraints as "D1: text [U]" lines (save and reassign results)."""
    return [f"{x['id']}: {x['text']}{tag(x)}" for x in items]


def cmd_save(args):
    root = Path(args.root).resolve()
    tool, sid, how = identity_how(args)
    ts = import_ts(getattr(args, "ts", None))
    raw = sys.stdin.read()
    try:
        p = json.loads(raw)
    except json.JSONDecodeError as e:
        raise Reject(f"JSON 해석 실패: {e}. `wl.py help` 참고.")
    d = store(root)
    if not connected(d):
        raise Reject(no_work_msg({"works": {}}))
    with locked(d):
        index = index_or_new(d)
        try:
            sess = load_session(d, tool, sid)
        except SessionCorrupt:
            sess = None  # 손상: 무엇을 읽었는지 알 수 없으므로 없는 것으로 보고, 성공 시 새로 만든다
        explicit = isinstance(p, dict) and "work" in p
        if explicit and not (isinstance(p["work"], str) and p["work"].strip()):
            raise Reject(f'work는 비어 있지 않은 문자열(작업 id)이어야 합니다. 예: "work": "habit-plan". 받은 값: {json.dumps(p["work"], ensure_ascii=False)}')
        wid = p["work"] if explicit else (sess or {}).get("current_work")
        if not wid:
            raise Reject(no_work_msg(index))
        title = entry(index, wid)["title"]
        wd = work_dir(d, wid)
        events, prev = read_events(wd)
        state, _ = fold(events)
        arts, bodies = validate(p, root, state)
        refuse_stale_save(sess, wid, events, p, tool, sid, how)
        # writer.json은 마지막 작성자 정보. takeover는 선택(사용자가 명시적으로 넘길 때 기록)
        wpath = wd / "writer.json"
        writer = read_writer(wpath)  # 정보용: 읽을 수 없으면 없는 것으로 보고 저장 성공 시 덮어쓴다
        acquired = {"from": writer, "reason": p["takeover"]} if p.get("takeover") else None
        changes, ignored = save_changes(p, root, state, events, title, arts)
        refs = list(p.get("refs", [])) + ([{"occurred_at": ts}] if ts else [])  # 2.28.0 (U20): at stays the time of this save
        ev = new_event(events, prev, p["type"], tool, sid, p["summary"], p.get("quote"), refs, changes)
        for k in ("occurred_at", "source"):
            if k in p:
                ev[k] = p[k]
        if acquired:
            ev["writer_acquired"] = acquired
        apply_tasks(task_map(state), ev, strict=True)  # 2.35.0: next number, after references, no cycle — the whole save or nothing
        try:  # 상태 계산·렌더링 실패는 원장 추가 전에 거부로 바꾼다. 2.28.0 (U19): 시각순 fold라 원장 전체로 계산한다
            new_state, _ = fold(events + [ev])
            render(new_state, wid, title)
        except (TypeError, ValueError, KeyError, AttributeError) as e:
            raise Reject(f"상태를 만들 수 없는 입력입니다({type(e).__name__}: {e}). `wl.py help` 참고.")
        except Reject as e:
            if ts:  # the event goes where its time puts it, so a reference may not exist yet there or a later event may lose its target
                raise Reject(f"--ts {ts} 자리에 놓으면 기록이 맞지 않습니다: {e}")
            raise
        need, unreflected, self_quoted = check_quotes(p, arts, bodies, new_state)
        check = p.get("check") or {}
        if need:
            ev["check"] = {i: check[i] for i in need}
        if self_quoted:
            ev["self_quoted"] = self_quoted
        rebuilt = commit(d, index, wid, ev)
        write_atomic(wpath, json.dumps({"tool": tool, "session_id": sid, "seq": ev["seq"]}) + "\n")
        update_session(d, tool, sid, seen=(wid, ev["seq"]), saved_turn=(sess or {}).get("turn", 0))
        missing = missing_once(d, (tool, sid), wid, events + [ev], rebuilt)
    result = save_result(d, tool, sid, wid, ev, events, state, rebuilt, unreflected, self_quoted, missing, ignored)
    text = json.dumps(result, ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:  # 2.39.0: an unpaired surrogate (hand-edited ledger) would fail or print a non-UTF-8 byte: escape all
        text = json.dumps(result)
    print(text)


def multiset_diff(old, new):
    """2.39.0 (U44): (dropped, added) between two lists of strings, equal texts paired by count: [A, A, B] → [A, B] drops one A.
    dropped in the old order, added in the new order; a reordering alone gives ([], []). An item that is not a string (a
    hand-edited ledger: an object, a list) is paired by its JSON text and returned as it is, so it never raises."""
    def key(x):
        return (0, x) if isinstance(x, str) else (1, json.dumps(x, ensure_ascii=False, sort_keys=True, default=str))

    def minus(a, b):
        left = {}
        for x in b:
            left[key(x)] = left.get(key(x), 0) + 1
        out = []
        for x in a:
            if left.get(key(x)):
                left[key(x)] -= 1
            else:
                out.append(x)
        return out
    return minus(old, new), minus(new, old)


SAVE_FRONT = ("notice", "warning", "warning_core", "warning_install", "warning_worktree")  # 2.39.0: after counts and off, before work, seq and verified


def save_result(d, tool, sid, wid, ev, events, before, after, unreflected, self_quoted, missing, ignored):
    """2.39.0 (U44): the save success result — for decisions and waiting only what this save changed and the counts (the
    constraints, next action and warnings are still returned whole), counts and warnings before work, seq and verified
    (Codex cuts the middle of a long output and keeps its head and tail). The base is the state read under the lock (before) and the state commit returned (after),
    never the input: waiting_dropped·waiting_added (only when the input had waiting; multiset_diff) and decisions_changed (the
    decisions of the state after that this event made, as decision_text). The 2.38.0 keys decisions·waiting (the whole lists)
    are gone: show and show --json give the whole state. Other keys keep their values. Nothing here may raise: the event is
    already committed."""
    report = dict(core_report(events), **hooks_report(d, tool, sid))
    waits = lambda s: s["waiting"] if isinstance(s.get("waiting"), list) else []  # a hand-edited ledger: not a list → none (never fail after the commit)
    out = {"ok": True, "saved": ev["id"],
           "open_decisions": len(open_decisions(after)), "waiting_count": len(waits(after))}
    dropped, added = multiset_diff(waits(before), waits(after)) if "waiting" in (ev.get("changes") or {}) else ([], [])
    if dropped:
        out["waiting_dropped_n"] = len(dropped)
    out.update(off_flag(d))
    out.update((k, report[k]) for k in SAVE_FRONT if k in report)
    out.update({"work": wid, "seq": ev["seq"], "verified": True})
    out.update(closed_topics(ev, after))
    if dropped:
        out["waiting_dropped"] = dropped
    if added:
        out["waiting_added"] = added
    made = [x for x in after["decisions"] if x.get("event") == ev["id"]]
    if made:
        out["decisions_changed"] = [decision_text(x) for x in made]
    out.update({"constraints": rule_lines(after["constraints"]), "next_action": after["next_action"]})
    if missing:
        out["artifacts_missing"] = missing
    out.update({"unreflected": unreflected, "self_quoted": self_quoted,
                "ignored_duplicates": [x if isinstance(x, str) else x["text"] for x in ignored]})
    if after.get("closed_groups"):
        out["closed_groups"] = len(after["closed_groups"])
    out.update((k, v) for k, v in report.items() if k not in SAVE_FRONT and k != "hooks")  # a key those functions add later still shows
    out["hooks"] = report["hooks"]
    return out


def cmd_skip(args):
    """Read-only turn: skipped_turn = turn. Writes nothing to the ledger."""
    if not str(args.arg or "").strip():
        raise Reject('skip에는 이유가 필요합니다: wl.py skip "읽기 전용: 질문에 답만 함"')
    d = store(args.root)
    tool, sid = identity(args)
    if not connected(d):
        print(json.dumps({"ok": True, "turn": 0}))
        return
    with locked(d):
        s = session_or_new(d, tool, sid)
        turn = s["turn"]
        update_session(d, tool, sid, skipped_turn=turn)
        missing, cur = [], s.get("current_work")
        if cur and work_dir(d, cur).is_dir():
            try:
                evs, _ = read_events(work_dir(d, cur))
                missing = missing_once(d, (tool, sid), cur, evs, fold(evs)[0])
            except (Reject, OSError, ValueError):
                pass
    print(json.dumps({"ok": True, "turn": turn, **({"artifacts_missing": missing} if missing else {}), **off_flag(d),
                      **hooks_report(d, tool, sid)}, ensure_ascii=False))


# --- 작업 선택 ---

def need_quote(args, usage, said="작업을 지정한"):
    if not str(args.quote or "").strip():
        raise Reject(f"사용자 원문이 필요합니다: {usage}. 사용자가 {said} 말을 그대로 --quote에 넣으세요.")


def connected_store(args, event, tail=""):
    """The store of args.root, or the not-connected refusal (not_connected_text with `event`, then `tail`): use·rename·
    reassign·on·off."""
    d = store(args.root)
    if not connected(d):
        raise Reject(not_connected_text(args, d, event) + tail)
    return d


def clean_title(text):
    """A title as given to new-work·rename·reassign --new: a leading "새 작업:" dropped, spaces trimmed ('' when nothing is left)."""
    return NEW_WORK_PREFIX.sub("", str(text or "")).strip()


def cmd_version(args):
    """설치 확인용: 코어 버전과 원장 형식. .worklog 없이도 동작한다."""
    print(json.dumps({"version": VERSION, "format": FORMAT}))


def cmd_works(args):
    d = store(args.root)
    index = (load_index(d) if connected(d) else None) or {"works": {}}
    who = try_identity(args)
    current = session_or_new(d, *who)["current_work"] if who and connected(d) else None
    print(json.dumps({"ok": True, "current_work": current,
                      "works": [dict(id=i, **w) for i, w in sorted_works(index["works"])], **off_flag(d)}, ensure_ascii=False))


def cmd_use(args):
    if not args.arg:
        raise Reject('use <id> --quote "<사용자 원문>" 형식입니다.')
    tool, sid = identity(args)
    need_quote(args, f'use {args.arg} --quote "<사용자 원문>"')
    d = connected_store(args, "use")
    with locked(d):
        w = entry(index_or_new(d), args.arg)
        # use는 show처럼 현황을 보여 주고 읽은 것으로 친다: use 직후 save가 "show 먼저"로 막히지 않는다
        text = read_work(d, args.arg, w["title"], (tool, sid), call_tool(args), current_work=args.arg,
                         selected_turn=session_or_new(d, tool, sid)["turn"])
    print(f"[use] 현재 작업: {args.arg} · {w['title']} · {w['status']}\n" + off_note(d) + hooks_note(d, (tool, sid)) + text, end="")


def other_constraints(d, index, wid):
    """Active constraints of the other works, as "id N개" parts — a new work inherits none of them."""
    parts = []
    for other in sorted(index["works"]):
        if other == wid:
            continue
        try:
            n = len(fold(read_events(work_dir(d, other))[0])[0]["constraints"])
        except (Reject, OSError, ValueError):
            continue
        if n:
            parts.append(f"{other} {n}개")
    return parts


def new_work_refusal(sess, index, force):
    """Inside locked(d): refuse a second new work of one session in one turn (new-work, and reassign --new since 2.27.0).
    It is usually a retry after an unclear result, and would make "<id>-2" (2.25.0). 2.26.0: turn 0 too (the first connection
    turn is the one that matters most), and the marker new_work_turn/new_work_id is written before index.json: a retry after a
    failed index write is let through (the id is not in the index), a retry after a failed session write is refused (the work exists)."""
    made = sess["new_work_id"]
    if sess["new_work_turn"] == sess["turn"] and (made is None or made in index["works"]) and not force:
        made = made or sess["current_work"]
        raise Reject(f"이 세션은 이번 턴에 이미 new-work로 작업 {made}를 만들었습니다. 재시도라면 works로 확인하고 그 작업을 그대로 쓰세요"
                     f"(현재 작업이 {made}가 아니면 use {made} --quote). 정말 하나 더 만들려면 --force를 붙이세요.")


def create_work(d, index, who, sess, title, origin=None, **session_changes):
    """Inside locked(d): a new index entry and an empty work folder (no event: the first save or reassign writes the ledger).
    The session's retry marker (new_work_turn, new_work_id, new_work_from = origin, plus session_changes) is written before
    index.json. Returns the id. Shared by new-work (origin None) and reassign --new (2.27.0, origin = new_work_origin(…))."""
    made = sess["new_work_id"]
    works = works_root(d)
    taken = set(index["works"]) | ({p.name for p in works.iterdir()} if works.is_dir() else set())
    if made and made not in index["works"] and (works / made).is_dir() and not any((works / made).iterdir()):
        taken.discard(made)  # the empty folder an earlier attempt of this turn made before its index write failed: reuse the id
    wid = make_id(title, taken)
    update_session(d, *who, new_work_turn=sess["turn"], new_work_id=wid, new_work_from=origin, **session_changes)
    at = now()
    index["works"][wid] = {"title": title, "status": "ACTIVE", "created_at": at, "updated_at": at, "last_seq": 0}
    work_dir(d, wid).mkdir(parents=True, exist_ok=True)
    write_index(d, index)
    return wid


def others_notice(others):
    """new-work's (and reassign --new's) notice part: the other works' constraints do not apply to the new one."""
    return ("다른 작업의 유효 제약은 이 작업에 적용되지 않습니다: " + ", ".join(others)
            + ". 이어받을 결정·제약은 이 작업을 맡긴 프롬프트에 적힌 것만 다시 저장하세요. 프롬프트에 없으면 사용자에게 확인하세요.")


def cmd_new_work(args):
    title = clean_title(args.arg)  # "새 작업: 제목"을 그대로 넣어도 제목만 남긴다
    if not title:
        raise Reject('new-work "<제목>" --quote "<사용자 원문>" 형식입니다.')
    tool, sid = identity(args)
    need_quote(args, f'new-work "{title}" --quote "<사용자 원문>"')
    d = store(args.root)
    fresh = not connected(d)  # 2.21.0: 폴더를 처음 만드는 new-work가 이 프로젝트를 연결한다
    d.mkdir(exist_ok=True)
    with locked(d):
        sess = session_or_new(d, tool, sid)
        index = index_or_new(d)
        new_work_refusal(sess, index, getattr(args, "force", False))
        # fresh: the hooks of this session ran while the folder was not connected and could not leave a record, so the
        # "Hook 미작동 의심" warning would be wrong here; "connect" in hooks_seen stands for them until a hook records itself.
        wid = create_work(d, index, (tool, sid), sess, title, **({"hooks_seen": {"connect": now()}} if fresh else {}))
        update_session(d, tool, sid, current_work=wid, selected_turn=sess["turn"])
        others = other_constraints(d, index, wid)
    result = {"ok": True, "id": wid, "title": title, "current_work": wid}
    if fresh:
        changed, notes = connect(d.parent, tool)
        result.update(connected=True, connected_changed=changed, connected_notes=notes)
    notices = []
    if others:
        notices.append(others_notice(others))
    above = next((p for p in d.parent.parents if (p / ".worklog" / "index.json").is_file()), None)  # works there, not ~/.worklog (WL_HOME) or an empty connection
    if above:  # 상위 폴더에 이미 기록이 있으면 하위에 따로 기록하는 것이 맞는지 확인한다(기록이 갈라진다)
        notices.append(f"상위 폴더 {above}에 Worklog가 있습니다. 이 하위 폴더에 따로 기록하려는 것이 맞는지 사용자에게 확인하세요.")
    report = hooks_report(d, tool, sid)
    report.pop("notice", None)  # 2.26.0: new-work's notice means "constraints of other works do not apply" (the rules ask the user
    # then); the first-connection notice goes with the turn's save·skip results only, hooks stay null here
    if notices:
        result["notice"] = " ".join(notices)
    print(json.dumps({**result, **off_flag(d), **report}, ensure_ascii=False))


def set_status(args, status, summary):
    """archive/reopen: CHECKPOINT event with the status change + index status. No quote needed."""
    wid = args.arg
    tool, sid = identity(args)
    d = store(args.root)
    if not connected(d):
        raise Reject(f"없는 작업입니다: {wid}. 작업 목록: (없음)")
    with locked(d):
        index = index_or_new(d)
        if entry(index, wid)["status"] == status:
            raise Reject(f"작업 {wid}는 이미 {status}입니다.")
        events, prev = read_events(work_dir(d, wid))
        ev = new_event(events, prev, "CHECKPOINT", tool, sid, summary, None, [], {"status": status})
        rebuilt = commit(d, index, wid, ev)
        mark_seen_if_current(d, tool, sid, wid, len(events), ev["seq"])  # 최신을 보던 세션은 자기 사건 뒤도 최신
    if rebuilt["status"] != status:  # 2.28.0: the status the fold gives, not the one asked for (a later-dated event can override it)
        print(json.dumps({"ok": False, "work": wid, "status": rebuilt["status"], "requested": status, "saved": ev["id"], "seq": ev["seq"],
                          "error": f"상태를 바꾸지 못했습니다: 실제 {rebuilt['status']}"}, ensure_ascii=False))
        sys.exit(2)
    print(json.dumps({"ok": True, "work": wid, "status": status, "saved": ev["id"], "seq": ev["seq"]}, ensure_ascii=False))


def cmd_archive(args):
    set_status(args, "COMPLETED", "작업 보관")


def cmd_reopen(args):
    if getattr(args, "closed", None) is not None:  # 2.30.0 (U28 B1): reopen --closed <label> reopens a closed group, not the work
        return reopen_closed(args)
    set_status(args, "ACTIVE", "작업 재개")


# --- 닫기·열기 (2.30.0, U28). 끝난 하위 작업의 결정을 묶음으로 닫아 주입·show에서 한 줄로 접는다. 원장은 CHANGE의 선택 필드 ---

DECISION_ID = re.compile(r"D(\d{1,6})")
CLOSE_FIELDS = {"work", "ids", "label", "note", "artifacts"}
LABEL_MAX = 60


def decision_ids(spec, next_d):
    """"D54-D65, D67" or ["D54-D65", "D67"] → those decision ids, sorted by number. Every id must have been given out
    (D1..D<next_d - 1>); whether it is still valid or open is the caller's question."""
    parts = spec if isinstance(spec, list) else str(spec).split(",")
    out = set()
    for part in parts:
        lo, _, hi = str(part).replace(" ", "").partition("-")
        a, b = DECISION_ID.fullmatch(lo), DECISION_ID.fullmatch(hi or lo)
        if not (a and b) or int(a.group(1)) < 1 or int(a.group(1)) > int(b.group(1)):
            raise Reject(f'close의 ids 형식: "D54-D65, D67" 또는 ["D54-D65", "D67"] (받은 값: {json.dumps(spec, ensure_ascii=False)})')
        out.update(range(int(a.group(1)), int(b.group(1)) + 1))
    unknown = sorted(n for n in out if n >= next_d)
    if unknown:
        raise Reject(f"작업에 없는 결정: {['D%d' % n for n in unknown]}(마지막 번호 D{next_d - 1}).")
    return [f"D{n}" for n in sorted(out)]


def close_input(raw):
    """close's stdin JSON, checked: (work or None, ids spec or None, label, note, artifact globs)."""
    try:
        p = json.loads(raw)
    except json.JSONDecodeError as e:
        raise Reject(f"JSON 해석 실패: {e}. `wl.py help` 참고.")
    if not isinstance(p, dict):
        raise Reject('close 입력은 JSON 객체입니다. 예: {"ids": "D54-D65, D67", "label": "2.27.0", "note": "주요 주제 두세 개"}')
    unknown = set(p) - CLOSE_FIELDS
    if unknown:
        raise Reject(f"알 수 없는 필드: {sorted(unknown)}. close 필드: {sorted(CLOSE_FIELDS)}")
    label = p.get("label")
    if not isinstance(label, str) or not label.strip() or "\n" in label or len(label.strip()) > LABEL_MAX:
        raise Reject(f"label은 {LABEL_MAX}자 이내의 한 줄 문자열이어야 합니다(예: \"2.27.0\").")
    note = p.get("note")
    if not isinstance(note, str) or not note.strip():
        raise Reject("note가 필요합니다: 그 묶음의 주요 주제 두세 개(나중에 어느 묶음을 열지 고르는 단서).")
    ids = p.get("ids")
    if ids is not None and not (isinstance(ids, str) and ids.strip()
                                or isinstance(ids, list) and ids and all(isinstance(x, str) for x in ids)):
        raise Reject('ids는 "D54-D65, D67" 같은 문자열이나 문자열 목록입니다.')
    globs = p.get("artifacts", [])
    if not isinstance(globs, list) or not all(isinstance(g, str) and g.strip() for g in globs):
        raise Reject('artifacts는 [".review/*", "runs/*"] 같은 경로·글롭 문자열 목록입니다.')
    if ids is None and not globs:
        raise Reject("ids나 artifacts 중 하나는 있어야 합니다.")
    work = p.get("work")
    if work is not None and not (isinstance(work, str) and work.strip()):
        raise Reject("work는 비어 있지 않은 문자열(작업 id)이어야 합니다.")
    return work, ids, label.strip(), " ".join(note.split()), [g.strip() for g in globs]


def glob_match(root, path, pattern):
    """An artifact path against a close glob: the recorded spelling, or the path relative to the project for an absolute path
    inside it. A pattern ending in / means everything under that folder."""
    pattern = pattern + "*" if pattern.endswith("/") else pattern
    names = [path]
    if os.path.isabs(path):
        rel = os.path.relpath(path, root)
        if rel != ".." and not rel.startswith(".." + os.sep):
            names.append(rel)
    return any(fnmatch.fnmatchcase(n, pattern) for n in names)


def closed_work(d, args, index, who, wid=None):
    """The work close·reopen --closed·show --closed act on: the JSON's work, --work, else this session's current work."""
    wid = wid or getattr(args, "work", None) or current_work(d, who, index)
    if not wid:
        raise Reject(no_work_msg(index))
    return wid, entry(index, wid)["title"]


def cmd_close(args):
    """2.30.0 (U28 B1·B4·B10): close a finished sub-work's decisions (and artifacts) as one labelled group. Run after the user
    approved. Decisions in the range that were already replaced (or moved out) are left out and reported, so are ones already
    closed under another label. A label is unique among the closed groups of the work (correct a range: reopen --closed, then
    close again). Writes one CHANGE event with changes.decisions_close; no quote (the approval is the user's turn)."""
    work, spec, label, note, globs = close_input(sys.stdin.read())
    tool, sid = identity(args)
    d = store(args.root)
    if not connected(d):
        raise Reject(no_work_msg({"works": {}}))
    with locked(d):
        index = index_or_new(d)
        wid, _ = closed_work(d, args, index, (tool, sid), work)
        events, prev = read_events(work_dir(d, wid))
        state, n = fold(events)
        labels = [g["label"] for g in state.get("closed_groups") or []]
        if label in labels:
            raise Reject(f"이미 닫힌 묶음 라벨입니다: {label}. 범위를 고치려면 reopen --closed \"{label}\" 뒤 같은 라벨로 다시 close합니다.")
        wanted = decision_ids(spec, n["next_d"]) if spec is not None else []
        valid = {x["id"]: x for x in state["decisions"]}
        ids = [i for i in wanted if i in valid and not valid[i].get("closed")]
        replaced = [i for i in wanted if i not in valid]
        already = [i for i in wanted if i in valid and valid[i].get("closed")]
        arts = []
        for g in globs:
            hit = [a for a in state["artifacts"] if glob_match(d.parent, a["path"], g)]
            if not hit:
                raise Reject(f"artifacts {g!r}에 맞는 산출물이 없습니다. 기록된 경로(show의 산출물 절)로 다시 적으세요.")
            arts += [a["path"] for a in hit if not a.get("closed") and a["path"] not in arts]
        if not ids and not arts:
            raise Reject(f"닫을 열린 결정·산출물이 없습니다(대체됨 {replaced or '없음'}, 이미 닫힘 {already or '없음'}).")
        span = (ids[0] if len(ids) == 1 else f"{ids[0]}–{ids[-1]}") + f", {len(ids)}건" if ids else "결정 없음"
        summary = f"묶음 닫기: {label} ({span}" + (f", 산출물 {len(arts)}개" if arts else "") + f"): {note}"
        ev = new_event(events, prev, "CHANGE", tool, sid, summary, None, [],
                       {"decisions_close": dict({"label": label, "ids": ids, "note": note}, **({"artifacts": arts} if arts else {}))})
        commit(d, index, wid, ev)
        mark_seen_if_current(d, tool, sid, wid, len(events), ev["seq"])
    print(json.dumps({"ok": True, "work": wid, "label": label, "closed": ids, "count": len(ids), "artifacts": len(arts),
                      **({"skipped_replaced": replaced} if replaced else {}), **({"skipped_closed": already} if already else {}),
                      "saved": ev["id"], "seq": ev["seq"]}, ensure_ascii=False))


def reopen_closed(args):
    """reopen --closed <label> (2.30.0, U28 B1·B3): take the closed mark off a group — its decisions show and need check again;
    a decision replaced while closed stays replaced. One CHANGE event with changes.decisions_reopen."""
    label = args.closed
    if label is True or not str(label).strip():
        raise Reject("reopen --closed <label> 형식입니다. 라벨은 show --closed로 확인합니다.")
    label = str(label).strip()
    tool, sid = identity(args)
    d = store(args.root)
    if not connected(d):
        raise Reject(no_work_msg({"works": {}}))
    with locked(d):
        index = index_or_new(d)
        wid, _ = closed_work(d, args, index, (tool, sid), args.arg)
        events, prev = read_events(work_dir(d, wid))
        state, _ = fold(events)
        group = next((g for g in state.get("closed_groups") or [] if g["label"] == label), None)
        if not group:
            raise Reject(f"닫힌 묶음에 없는 라벨입니다: {label}. 현재: {[g['label'] for g in state.get('closed_groups') or []]}")
        ids = [x["id"] for x in state["decisions"] if x.get("closed") == label]
        arts = [a["path"] for a in state["artifacts"] if a.get("closed") == label]
        ev = new_event(events, prev, "CHANGE", tool, sid, f"묶음 열기: {label} (결정 {len(ids)}건, 산출물 {len(arts)}개)", None, [],
                       {"decisions_reopen": {"label": label}})
        commit(d, index, wid, ev)
        mark_seen_if_current(d, tool, sid, wid, len(events), ev["seq"])
    print(json.dumps({"ok": True, "work": wid, "reopened": label, "decisions": ids, "artifacts": len(arts),
                      "saved": ev["id"], "seq": ev["seq"]}, ensure_ascii=False))


def closed_text(s, wid, title, label=None, every=False):
    """show --closed (the group lines), show --closed <label> (that group in full), show --closed --all (every closed decision)."""
    groups = s.get("closed_groups") or []
    if label is None and not every:
        out = [f"# 닫힌 묶음 — {wid} · {title} ({len(groups)}개)"]
        for g in groups:
            again, other, away = reopened_artifacts(g, s)
            out.append(group_line(g, s) + ("" if g in live_groups(s) else " — 남은 항목 없음(state.md·주입에서는 접힘)"))
            if again or other or away:
                out.append(f"  - 닫은 뒤 다시 열린 산출물 {len(again)}개·다른 묶음으로 닫힌 산출물 {len(other)}개·"
                           f"옮겨지거나 지워진 산출물 {len(away)}개 → show --closed {g['label']}")
        if not groups:
            out.append("- (없음)")
        if groups:
            out.append("전문: show --closed <label> · 닫힌 결정 전부: show --closed --all · 다시 손댈 때: reopen --closed <label>")
        return "\n".join(out) + "\n"
    if label is not None:
        chosen = [g for g in groups if g["label"] == label]
        if not chosen:
            raise Reject(f"닫힌 묶음에 없는 라벨입니다: {label}. 현재: {[g['label'] for g in groups]}")
    else:
        chosen = groups
    by_id = {x["id"]: x for x in s["decisions"]}
    replaced = {x["id"]: x.get("by_event") for x in s["superseded"]}
    out = [f"# 닫힌 결정 — {wid} · {title}" + (f" · {label}" if label is not None else f" · 전부 {len(chosen)}묶음")]
    for g in chosen:
        out += ["", f"## {g['label']} — {str(g.get('at'))[:10]} 닫음({g.get('event')}): {g['note']}"]
        out += [decision_line(x) for x in s["decisions"] if x.get("closed") == g["label"]] or ["- (남은 결정 없음)"]
        gone = [i for i in g["ids"] if i not in by_id or by_id[i].get("closed") != g["label"]]
        if gone:
            out.append("- 닫은 뒤 대체·이관된 결정: " + ", ".join(f"{i}({replaced[i]})" if replaced.get(i) else i for i in gone)
                       + " → events.jsonl")
        arts = [a for a in s["artifacts"] if a.get("closed") == g["label"]]
        if arts:
            out += [f"- 산출물 {a['path']} sha256:{a['sha256'][:12]} ({a['event']})" for a in arts]
        again, other, away = reopened_artifacts(g, s)
        if again:
            out.append("- 닫은 뒤 다시 기록돼 열린 산출물(지금 산출물 절에 있음): " + ", ".join(again))
        for lab in dict.fromkeys(other.values()):  # 다른 묶음의 라벨별 한 줄, 이 묶음의 산출물 경로 순서대로
            out.append(f"- 닫은 뒤 다시 기록돼 다른 묶음에 닫힌 산출물 [{lab}]: " + ", ".join(p for p, x in other.items() if x == lab)
                       + f" → show --closed {lab}")
        if away:
            out.append("- 닫은 뒤 옮겨지거나 지워진 산출물: " + ", ".join(away) + " → events.jsonl")
    return "\n".join(out) + "\n"


def cmd_find(args):
    """2.30.0 (U28 B6): stub for the search module call (U29). Without the module one line and exit 0 (not an error); with
    worklog-global registered in WL_HOME/modules.json, a line that the call comes in a later version."""
    if "worklog-global" in installed_modules():
        print("검색 모듈(worklog-global)이 설치돼 있지만 코어의 모듈 호출은 다음 버전에서 연결됩니다. 지금은 옛 근거를 show --closed로 찾습니다.")
    else:
        print("검색 모듈이 없습니다(worklog-global). 옛 근거는 show --closed로 찾습니다.")


# --- 잘못 고른 작업의 정정 (2.25.0). 원장은 작업별 추가 전용: 사건을 옮기지 않고 양쪽에 서로를 가리키는 CORRECTION을 남긴다 ---
# 바깥 의존 함수(29, 2.35.0: apply_tasks task_map t_num 추가): apply_tasks clean_title commit connected_store create_work entry fold identity index_or_new locked mark_seen_if_current need_quote new_event new_work_refusal norm other_constraints others_notice project projection_ok read_events rule_lines session_or_new sha t_num task_map title_slug update_session work_dir write_index (+ 상수 REASSIGNED_MAX·TASK_KEYS, 예외 Reject·SessionCorrupt)
# 이 구역은 `import wl`·형제 파일 분리를 전제하지 않는다(분리는 보류, 2026-10-22 결정). 위 목록은 경계 표시이며 옮길 때의 비용 기준이다.

EVENT_ID = re.compile(r"E(\d{1,6})")


def event_ids(spec, events):
    """"E0003-E0005", "E0003,E0005" or "E0003" → those ids of this work, in ledger order (each must exist)."""
    have, out = {e["id"] for e in events}, []
    for part in str(spec or "").replace(" ", "").split(","):
        lo, _, hi = part.partition("-")
        a, b = EVENT_ID.fullmatch(lo), EVENT_ID.fullmatch(hi or lo)
        if not (a and b) or int(a.group(1)) > int(b.group(1)):
            raise Reject(f"--events 형식: E0003-E0005 또는 E0003,E0007 (받은 값: {spec!r})")
        out += [f"E{n:04d}" for n in range(int(a.group(1)), int(b.group(1)) + 1)]
    missing = [i for i in out if i not in have]
    if missing:
        raise Reject(f"작업에 없는 사건: {missing}. show의 사건 목록에서 범위를 고르세요.")
    return sorted(set(out))


def ref_ids(e, kind, work=None):
    """The ids of event e's refs of this kind; a ref that names a work must name `work` (misfiled refs name none)."""
    return {r.get("id") for r in e.get("refs") or [] if isinstance(r, dict) and r.get("kind") == kind and r.get("work", work) == work}


def event_span(ids):
    """The events part of reassign's CORRECTION summaries: "E0003", "E0003-E0005" for an unbroken run, else "E0003, E0007"."""
    return ids[0] if len(ids) == 1 else (f"{ids[0]}-{ids[-1]}" if len(ids) == int(ids[-1][1:]) - int(ids[0][1:]) + 1 else ", ".join(ids))


def error_text(e):
    """reassign's partial "error": a Reject's own text, else "<exception type>: <message>"."""
    return f"{type(e).__name__}: {e}" if not isinstance(e, Reject) else str(e)


def refuse_new_slug(index, wrong, title, spec):
    """reassign --new (2.27.0) with no earlier run's work to continue: refuse a title whose id would be the wrong work's, or an
    existing work's (that work is the target then). A title with no usable slug becomes "work…" and is never refused here."""
    slug = title_slug(title)
    if slug == wrong:  # N-3: the clash advice below would say "reassign recipe recipe"
        raise Reject(f"--new 제목으로 만들 작업 id가 잘못된 작업의 id({wrong})와 같습니다. 다른 제목을 쓰세요.")
    if slug and not slug.replace("-", "").isdigit() and slug in index["works"]:
        raise Reject(f"--new 제목의 작업 id {slug}가 이미 있습니다(제목: {index['works'][slug]['title']}). 그 작업으로 옮기려면 "
                     f"reassign {wrong} {slug} --events {spec} --quote \"<원문>\", 새 작업이 맞으면 다른 제목을 쓰세요.")


def refuse_refiled_twice(d, index, wrong, right, wevents, sel):
    """An event already refiled to another work is not refiled again (its rules left this work then). 2.26.0: judged from
    every work's refiled_from refs (written first), and from the wrong work's own misfiled marks (2.25.0 ledgers).
    right is None for reassign --new before the work exists."""
    for other in sorted(set(index["works"]) - {wrong, right}):
        try:
            oevents = read_events(work_dir(d, other))[0]
        except Reject as e:  # 2.26.0 (N02): a ledger that cannot be read is not an empty history
            raise Reject(f"작업 {other}의 원장을 읽을 수 없어 이미 옮긴 사건인지 확인할 수 없습니다({e}). 아무것도 쓰지 않았습니다. "
                         "고치지 말고 사용자에게 보고하세요.")
        for e in oevents:
            hit = ref_ids(e, "refiled_from", wrong) & sel if e.get("type") == "CORRECTION" else set()
            if hit:
                raise Reject(f"이미 {other}로 옮긴 사건입니다: {', '.join(sorted(hit))}({other} {e['id']}). show --work {other}로 확인하세요.")
    for e in wevents:
        hit = ref_ids(e, "misfiled") & sel if e.get("type") == "CORRECTION" else set()
        other = next((r.get("work") for r in e.get("refs") or [] if isinstance(r, dict) and r.get("kind") == "refiled_to"
                      and r.get("work") != right), None)
        if hit and other:
            raise Reject(f"이미 {other}로 옮긴 사건입니다: {', '.join(sorted(hit))}({wrong} {e['id']}). show --work {other}로 확인하세요.")


REASSIGN_STEPS = ("refiled", "refiled_state", "misfiled", "misfiled_state", "session")


def reassign_progress(d, wrong, right, ids, who):
    """Inside locked(d), 2.26.0: which steps of `reassign wrong right --events ids` are on disk, read fresh. refiled = the right
    work's CORRECTION whose refiled_from refs are exactly these events; refiled_state = that work's state.json·state.md and index
    entry match its ledger; misfiled = the wrong work's CORRECTION with exactly these misfiled refs and a refiled_to the right work;
    misfiled_state = the same for the wrong work; session = this session's current work is the right work and it has seen the
    refiled event, or (reassigned mark) this session's session step was done and the user selected a work at that turn or later.
    misfiled also needs its refiled_to (or a later `[misfiled → right] 대상 정정` event's) to name the refiled event: a 2.25.0
    partial run predicted that id (F05). Also returns the events and the link a's marks give now."""
    index = index_or_new(d)
    (wevents, wprev), (revents, rprev) = read_events(work_dir(d, wrong)), read_events(work_dir(d, right))
    ev_b = next((e for e in revents if e.get("type") == "CORRECTION" and sorted(ref_ids(e, "refiled_from", wrong)) == ids), None)
    ev_a = next((e for e in wevents if e.get("type") == "CORRECTION" and sorted(ref_ids(e, "misfiled")) == ids
                 and ref_ids(e, "refiled_to", right)), None)
    link = None
    if ev_a:  # the latest correction of ev_a's target wins (2.26.0 F05), else ev_a's own refiled_to
        fixes = [e for e in wevents if ev_a["id"] in ref_ids(e, "corrects") and ref_ids(e, "refiled_to", right)]
        link = next(iter(ref_ids(fixes[-1] if fixes else ev_a, "refiled_to", right)), None)
    s = session_or_new(d, *who)
    turns = [t for m, _, t in (x.rpartition("@") for x in s["reassigned"]) if ev_b and m == f"{right}:{ev_b['id']}" and t.isdigit()]
    moved_on = bool(turns) and s["selected_turn"] >= int(turns[-1])

    def state_ok(wid, events):
        w, st = index["works"][wid], fold(events)[0]
        return all(projection_ok(work_dir(d, wid), st, wid, w["title"], events)) and (w["last_seq"], w["status"]) == (len(events), st["status"])
    steps = {"refiled": bool(ev_b), "refiled_state": bool(ev_b) and state_ok(right, revents),
             "misfiled": bool(ev_a and ev_b) and link == ev_b["id"], "misfiled_state": bool(ev_a) and state_ok(wrong, wevents),
             "session": bool(ev_b) and ((s["current_work"] == right and s["last_seen"].get(right, 0) >= ev_b["seq"]) or moved_on)}
    return {"steps": steps, "index": index, "refiled": ev_b, "misfiled": ev_a, "wrong": (wevents, wprev), "right": (revents, rprev)}


def repair_state(d, index, wid):
    """Inside locked(d): rebuild one work's projection and index entry from its ledger (reassign recovery, 2.26.0)."""
    events, _ = read_events(work_dir(d, wid))
    st = fold(events)[0]
    project(work_dir(d, wid), st, wid, index["works"][wid]["title"])
    index["works"][wid].update(last_seq=len(events), status=st["status"], **({"updated_at": events[-1]["at"]} if events else {}))
    write_index(d, index)


UPGRADE_WHY = "출처 승격: 같은 글자의 사용자 항목을 옮겨 옴(reassign)"


def refile_changes(rstate, decs, cons):
    """F07 (2.26.0): what the right work gets for the wrong work's decisions and constraints, judged by text and source. Not there
    → added with its source. Same text and source, or an incoming model item over an existing user one → skipped (already_there).
    An incoming user item over an existing model one → that model item is removed (decisions_remove / constraints_remove) and the
    text added again as user (upgraded), so the fold says user. Returns (changes, already_there, upgraded)."""
    changes, already, upgraded = {}, [], []
    for key, items, remove_key in (("decisions", decs, "decisions_remove"), ("constraints", cons, "constraints_remove")):
        have, add, remove, merged = {}, [], {}, {}
        for x in rstate[key]:
            have.setdefault(norm(x["text"]), x)
        for x in items:  # 2.26.0 (F07): one item per text in the selection, a user one over a model one whatever the order
            k = norm(x["text"])
            if k not in merged or (x.get("source") == "user" and merged[k].get("source") != "user"):
                merged[k] = x
        for x in merged.values():
            item = dict(text=x["text"], **({"source": x["source"]} if x.get("source") else {}))
            old = have.get(norm(x["text"]))
            if old is not None and not (x.get("source") == "user" and old.get("source") == "model" and old.get("id")):
                already.append(x["text"])
                continue
            if old is not None:
                remove[old["id"]] = UPGRADE_WHY
                upgraded.append(x["text"])
            add.append(item)
        if remove:
            changes[remove_key] = remove
        if add:
            changes[key] = add
    return changes, already, upgraded


def new_work_origin(wrong, ids):
    """The session marker new_work_from of reassign --new (2.27.0): which work and events this creation is for."""
    return f"{wrong}:{','.join(ids)}"


def new_target_resume(d, index, who, title, wrong, ids):
    """reassign --new re-run (2.27.0): the work an earlier run of the same command created. Only when this session's marker says
    so — new_work_id is that work and new_work_from names `wrong` and exactly these events — and the work has this title and a
    ledger that is empty or holds only this session's CORRECTIONs refiled from `wrong` with exactly these events. Any other work
    (another session's empty work too) is not continued: the caller refuses it as a slug clash. None if none."""
    sess = session_or_new(d, *who)
    wid = sess["new_work_id"]
    if not wid or wid == wrong or sess["new_work_from"] != new_work_origin(wrong, ids) or (index["works"].get(wid) or {}).get("title") != title:
        return None
    for e in read_events(work_dir(d, wid))[0]:
        if not (e.get("type") == "CORRECTION" and (e.get("tool"), e.get("session_id")) == tuple(who)
                and sorted(ref_ids(e, "refiled_from", wrong)) == ids):
            return None
    return wid


def new_work_probe(d, who, origin, wrong, ids):
    """reassign --new failed while creating the work (2.27.0, N02): read the disk again. Returns (the work id if this session's
    marker names it and it is in index.json, else None; reassign_progress of it or None)."""
    try:
        sess, index = session_or_new(d, *who), index_or_new(d)
    except (Reject, SessionCorrupt, OSError, ValueError):
        return None, None
    wid = sess["new_work_id"] if sess["new_work_from"] == origin else None
    if not wid or wid not in index["works"]:
        return None, None
    try:
        return wid, reassign_progress(d, wrong, wid, ids, who)
    except (Reject, OSError, ValueError):
        return wid, None


def refile_tasks(wevents, before, sel):
    """reassign (2.35.0): (moved, touched). moved = the tasks the selected events created, as they stand in `before` (the wrong
    work's state before its misfiled CORRECTION), by number; touched = {id: [keys]} for tasks made outside the selection that a
    selected event updated (the keys it gave, in TASK_KEYS order)."""
    have = task_map(before)
    moved = [t for t in before.get("tasks") or [] if t["created"] in sel]
    ids, touched = {t["id"] for t in moved}, {}
    for e in wevents:
        if e.get("id") not in sel:
            continue
        items = (e.get("changes") or {}).get("tasks")
        for x in items if isinstance(items, list) else []:  # a hand-edited item that is not an object or has no string id is skipped
            tid = x.get("id") if isinstance(x, dict) else None
            if isinstance(tid, str) and tid in have and tid not in ids:
                keys = touched.setdefault(tid, [])
                keys += [k for k in TASK_KEYS if k in x and k not in keys]
    return moved, {tid: [k for k in TASK_KEYS if k in keys] for tid, keys in sorted(touched.items(), key=lambda kv: t_num(kv[0]))}


def refuse_task_boundary(before, sel):
    """reassign (2.35.0), before anything is written: refuse when an after joins a task that moves (made by the selected events)
    and one that stays, either way — the numbers would point at the wrong work afterwards."""
    moved = {t["id"] for t in before.get("tasks") or [] if t["created"] in sel}
    pairs = [f"{t['id']} after {a}" for t in before.get("tasks") or [] for a in t["after"] if (t["id"] in moved) != (a in moved)]
    if moved and pairs:
        raise Reject(f"옮기는 할 일과 남는 할 일 사이에 after가 걸려 있습니다: {', '.join(pairs)}. 아무것도 쓰지 않았습니다. "
                     "먼저 save의 tasks로 그 after를 풀거나(after: []) 사건 범위를 바꾼 뒤 다시 실행하세요.")


def cmd_reassign(args):
    """reassign <wrong> <right> --events E0003-E0005 --quote (2.26.0 order): ⒜ CORRECTION in the right work that records the
    decisions and constraints those events added (new D/C ids, their source kept or upgraded, artifacts rehashed, original quotes
    in refs, refs point only at the wrong work's existing events), ⒝ CORRECTION in the wrong work that removes them, its refiled_to
    naming the id ⒜ really got, ⒞ the right work becomes this session's current work. One .lock. A failure anywhere is reported as
    partial with the steps that are done; the same command run again finds the steps on disk and does only the missing ones.
    2.27.0 (U15): `--new "<title>"` in place of <right> first creates the right work like new-work (same id rule, same same-turn
    refusal and marker, same notice; ⒜ carries goal = title) inside the same lock; a re-run finds that work by its title.
    2.35.0: tasks the events created move under the right work's next numbers (⒜ tasks, ⒝ cancels them; tasks_moved), an after
    across the boundary is refused before anything is written, and a task the range only updated stays (tasks_touched)."""
    wrong, right = args.arg, getattr(args, "arg2", None)
    new = getattr(args, "new", None)
    title = clean_title(new) if new is not None else None
    usage = 'reassign <잘못된 id> <맞는 id> --events E0003-E0005 --quote "<사용자 원문>"(맞는 작업이 아직 없으면 <맞는 id> 대신 --new "<제목>")'
    if new is not None and right:
        raise Reject(f"<맞는 id>({right})와 --new를 함께 쓸 수 없습니다. {usage}")
    if new is not None and not title:
        raise Reject(f"--new의 제목이 비어 있습니다. {usage}")
    if not (wrong and (right or title) and getattr(args, "events", None)):
        raise Reject(f"{usage} 형식입니다.")
    if wrong == right:
        raise Reject("잘못된 작업과 맞는 작업이 같습니다.")
    tool, sid = identity(args)
    need_quote(args, usage, said="잘못 골랐다고 한")
    d = connected_store(args, "reassign")
    who, result, failed, after, created = (tool, sid), None, None, None, None
    with locked(d):
        index = index_or_new(d)
        entry(index, wrong)
        wevents, _ = read_events(work_dir(d, wrong))
        ids = event_ids(args.events, wevents)
        origin = new_work_origin(wrong, ids)
        if title:  # --new (2.27.0): an earlier run's work, else checks now and creation after the double-refile checks below
            right = new_target_resume(d, index, who, title, wrong, ids)
            if not right:
                refuse_new_slug(index, wrong, title, args.events)
                sess = session_or_new(d, tool, sid)
                new_work_refusal(sess, index, getattr(args, "force", False))
        else:
            entry(index, right)
        span, sel = event_span(ids), set(ids)
        refuse_refiled_twice(d, index, wrong, right, wevents, sel)
        if title and not right:  # 2.35.0: the after boundary is checked before the new work is made
            refuse_task_boundary(fold(wevents)[0], sel)
        if title and not right:  # N02 (2.27.0): a failure from here on has changed the disk, so it is reported as partial
            try:
                right = created = create_work(d, index, who, sess, title, origin=origin)
                pr = reassign_progress(d, wrong, right, ids, who)
            except (Reject, SessionCorrupt, OSError, ValueError) as e:
                failed = error_text(e)
                created, after = new_work_probe(d, who, origin, wrong, ids)
                reassign_partial(failed, after, created, title)
        else:
            pr = reassign_progress(d, wrong, right, ids, who)
        steps, index, ev_b, ev_a = pr["steps"], pr["index"], pr["refiled"], pr["misfiled"]
        (wevents, wprev), (revents, rprev) = pr["wrong"], pr["right"]
        if all(steps.values()):
            raise Reject(f"이미 옮겼습니다: {wrong} {ev_a['id']} ↔ {right} {ev_b['id']}. show --work {right}로 확인하세요.")
        before, _ = fold(wevents[:ev_a["seq"] - 1] if ev_a else wevents)  # what those events had put in the wrong work
        decs = [x for x in before["decisions"] if x["event"] in sel]
        cons = [x for x in before["constraints"] if x["event"] in sel]
        arts = [x for x in before["artifacts"] if x["event"] in sel]
        moved_t, touched_t = refile_tasks(wevents, before, sel)  # 2.35.0
        if not ev_b:  # nothing written to the right work yet: an after across the boundary is refused here
            refuse_task_boundary(before, sel)
        corrected = None
        try:
            if not ev_b:  # ⒜ the right work first
                rstate = fold(revents)[0]
                changes = refile_changes(rstate, decs, cons)[0]
                base = max((t_num(i) for i in task_map(rstate)), default=0)  # 2.35.0: the moved tasks get the next numbers there
                renum = {t["id"]: f"T{base + n}" for n, t in enumerate(moved_t, 1)}
                if moved_t:
                    changes["tasks"] = [dict({"id": renum[t["id"]], "text": t["text"], "after": [renum[a] for a in t["after"]]},
                                             **({"done_when": t["done_when"]} if t.get("done_when") else {}),
                                             status=t["status"], source=t["source"]) for t in moved_t]
                if title and not revents:  # --new: the new work's first event sets its goal like a first save would
                    changes["goal"] = title
                new_a = [{"path": a["path"], "sha256": sha((d.parent / a["path"]).read_bytes())} for a in arts if (d.parent / a["path"]).is_file()]
                if new_a:
                    changes["artifacts"] = new_a
                by_id = {e["id"]: e for e in wevents}
                refs = [dict({"kind": "refiled_from", "work": wrong, "id": i}, **({"quote": by_id[i]["quote"]} if isinstance(by_id[i].get("quote"), str) else {}))
                        for i in ids] + ([{"kind": "correction", "work": wrong, "id": ev_a["id"]}] if ev_a else [])  # ev_a: a 2.25.0 partial run
                ev_b = new_event(revents, rprev, "CORRECTION", tool, sid, f"[refiled ← {wrong}] {span}", args.quote, refs, changes)
                apply_tasks(task_map(rstate), ev_b, strict=True)
                commit(d, index, right, ev_b)
            elif not steps["refiled_state"]:
                repair_state(d, index, right)
            if not ev_a:  # ⒝ the wrong work, pointing at the id ⒜ really got
                why = f"{right}로 옮김(reassign)"
                changes = {k: v for k, v in (("decisions_remove", {x["id"]: why for x in decs}),
                                             ("constraints_remove", {x["id"]: why for x in cons})) if v}
                have = task_map(before)  # 2.35.0: the tasks ⒜ really carries are cancelled here (⒜ from an older core carries none);
                carried = len((ev_b.get("changes") or {}).get("tasks") or [])  # a task the range only updated keeps that update,
                tasks_a = ([{"id": t["id"], "status": "cancelled"} for t in moved_t[:carried]]  # written again with its values now
                           + [dict({"id": tid}, **{k: have[tid][k] for k in keys}) for tid, keys in touched_t.items()])
                if tasks_a:
                    changes["tasks"] = tasks_a
                refs = [{"kind": "misfiled", "id": i} for i in ids] + [{"kind": "refiled_to", "work": right, "id": ev_b["id"]}]
                ev_a = new_event(wevents, wprev, "CORRECTION", tool, sid, f"[misfiled → {right}] {span}", args.quote, refs, changes)
                apply_tasks(task_map(fold(wevents)[0]), ev_a, strict=True)
                commit(d, index, wrong, ev_a)
                mark_seen_if_current(d, tool, sid, wrong, len(wevents), ev_a["seq"])
            elif not reassign_progress(d, wrong, right, ids, who)["steps"]["misfiled"]:
                # F05: a 2.25.0 partial run's mark names a predicted id that is not the refiled event. The ledger stays as it is;
                # one more CORRECTION in the wrong work names the real one (refs: corrects + refiled_to, no state change)
                wevents, wprev = read_events(work_dir(d, wrong))
                refs = [{"kind": "corrects", "id": ev_a["id"]}, {"kind": "refiled_to", "work": right, "id": ev_b["id"]}]
                corrected = new_event(wevents, wprev, "CORRECTION", tool, sid, f"[misfiled → {right}] 대상 정정 {ev_a['id']}", args.quote, refs, {})
                commit(d, index, wrong, corrected)
                mark_seen_if_current(d, tool, sid, wrong, len(wevents), corrected["seq"])
            elif not steps["misfiled_state"]:
                repair_state(d, index, wrong)
            if not steps["session"]:  # ⒞
                s = session_or_new(d, tool, sid)
                update_session(d, tool, sid, seen=(right, max(s["last_seen"].get(right, 0), ev_b["seq"])), current_work=right,
                               selected_turn=s["turn"], reassigned=(s["reassigned"] + [f"{right}:{ev_b['id']}@{s['turn']}"])[-REASSIGNED_MAX:])
        except (Reject, OSError, ValueError) as e:
            failed = error_text(e)
            try:
                after = reassign_progress(d, wrong, right, ids, who)
            except (Reject, OSError, ValueError):
                after = None
        else:
            revents = read_events(work_dir(d, right))[0]
            _, already, upgraded = refile_changes(fold(revents[:ev_b["seq"] - 1])[0], decs, cons)
            moved_paths = [a["path"] for a in (ev_b.get("changes") or {}).get("artifacts", [])]
            gone = [a["path"] for a in arts if a["path"] not in moved_paths]
            rebuilt = fold(revents)[0]
            resumed = [k for k in REASSIGN_STEPS if steps[k]]
            new_ids = [x.get("id") for x in (ev_b.get("changes") or {}).get("tasks") or []]  # from ⒜ itself, so a re-run says the same
            tasks_moved = dict(zip([t["id"] for t in moved_t], new_ids))
            tasks_left = [t["id"] for t in moved_t[len(new_ids):]]  # ⒜ from an older core (2.34.0 partial) carries no tasks: not moved
            result = {"ok": True, "from": wrong, "to": right, "events": ids, "misfiled": ev_a["id"], "refiled": ev_b["id"],
                      "moved": {"decisions": [x["id"] for x in decs], "constraints": [x["id"] for x in cons], "artifacts": moved_paths},
                      **({"artifacts_missing": gone} if gone else {}),
                      **({"already_there": already} if already else {}),  # same text already active in the right work: not added twice
                      **({"upgraded": upgraded} if upgraded else {}),     # 2.26.0: a model item there became the user item moved here
                      **({"resumed": resumed} if resumed else {}),        # 2.26.0: steps an earlier run had done (this run did the rest)
                      **({"corrected_ref": True, "ref_correction": corrected["id"]} if corrected else {}),  # 2.26.0 (F05)
                      **({"created": created} if created else {}),  # 2.27.0: --new made this work in this run
                      **({"tasks_moved": tasks_moved} if tasks_moved else {}),     # 2.35.0: old number → new number in the right work
                      **({"tasks_touched": list(touched_t)} if touched_t else {}),  # 2.35.0: made outside the range, only updated in it: stay
                      **({"tasks_left": tasks_left} if tasks_left else {}),        # 2.35.0: an older core's partial run: these stayed behind
                      "current_work": right,
                      "decisions": rule_lines(rebuilt["decisions"]), "constraints": rule_lines(rebuilt["constraints"])}
            others = other_constraints(d, index, right) if title else []
            if others:  # 2.27.0: the same notice as new-work
                result["notice"] = others_notice(others)
            if tasks_left:  # 2.35.0: no automatic move for an older core's ⒜; the model re-records them (rules: tasks, cancelled)
                left = (f"옮기지 않은 할 일: {', '.join(tasks_left)}(옛 코어가 시작한 reassign을 이어서 끝냄). "
                        f"맞는 작업 {right}에 save의 tasks로 다시 적은 뒤 잘못된 작업 {wrong}의 그 할 일을 cancelled로 바꾸세요.")
                result["notice"] = f"{result['notice']} {left}" if result.get("notice") else left
    if failed:
        reassign_partial(failed, after, created, title)
    print(json.dumps(result, ensure_ascii=False))


def reassign_partial(failed, after, created, title=None):
    """reassign's partial JSON (exit 2). done = the five steps on disk, None when they could not be read. --new (2.27.0, N02):
    created = the new work when it is in index.json; a failure before that has done none of the steps (done [])."""
    done = [k for k in REASSIGN_STEPS if after["steps"][k]] if after else ([] if title and not created else None)
    b_id = (after["refiled"] or {}).get("id") if after else None
    a_id = (after["misfiled"] or {}).get("id") if after else None
    print(json.dumps({"ok": False, "partial": True, "done": done, "refiled": b_id, "misfiled": a_id, "error": failed,
                      **({"created": created} if created else {}),
                      "next": "원인을 고친 뒤 같은 reassign 명령을 다시 실행한다(끝난 단계는 건너뛰고 빠진 단계만 한다).",
                      "message": f"reassign이 중간에 멈췄습니다(끝난 단계: {', '.join(done) if done else ('없음' if done is not None else '확인 못함')}). "
                                 "원인을 고친 뒤 같은 reassign 명령을 다시 실행하면 빠진 단계만 합니다."}, ensure_ascii=False))
    sys.exit(2)


def cmd_rename(args):
    """rename <id> "<new title>" --quote: index title only (the id and the ledger lines stay), plus one CHANGE event."""
    wid, title = args.arg, clean_title(getattr(args, "arg2", None))
    usage = 'rename <id> "<새 제목>" --quote "<사용자 원문>"'
    if not (wid and title):
        raise Reject(f"{usage} 형식입니다.")
    tool, sid = identity(args)
    need_quote(args, usage, said="제목을 바꾸라고 한")
    d = connected_store(args, "rename")
    with locked(d):
        index = index_or_new(d)
        w = entry(index, wid)
        old = w["title"]
        if old == title:
            raise Reject(f"작업 {wid}의 제목이 이미 '{title}'입니다.")
        events, prev = read_events(work_dir(d, wid))
        w["title"] = title  # commit writes the index and state.md (its heading shows the title)
        ev = new_event(events, prev, "CHANGE", tool, sid, f"제목 변경: {old} → {title}", args.quote, [], {})
        commit(d, index, wid, ev)
        mark_seen_if_current(d, tool, sid, wid, len(events), ev["seq"])
    print(json.dumps({"ok": True, "work": wid, "title": title, "old_title": old, "saved": ev["id"], "seq": ev["seq"]}, ensure_ascii=False))


# --- 읽기 ---

def current_work(d, who, index):
    """This session's current work id if it is still in the index, else None."""
    if not who:
        return None
    cur = session_or_new(d, *who)["current_work"]
    return cur if cur in index["works"] else None


def not_connected_text(args, d, event):
    """2.26.0: what show prints and use·rename·reassign·on·off refuse with in a folder that is not connected: the plain first
    line, then the hook's NOT_CONNECTED line (same function, `event` in place of SessionStart)."""
    info = root_info(os.getcwd()) if not getattr(args, "root_explicit", False) else None
    if not info or info["root"] != d.parent:
        info = {"root": d.parent, "cwd": d.parent, "git": git_top(d.parent), "outside": None}
    return NOT_CONNECTED_HEAD.format(root=d.parent) + "\n" + not_connected_line(info, False, event).rstrip("\n")


def no_work_guide(index):
    """The "## 현재 작업 없음" text of the SessionStart injection: EMPTY with auto=on → create without asking, else NO_WORK_GUIDE."""
    return EMPTY_GUIDE if not index["works"] and auto_mode() == "on" else NO_WORK_GUIDE


def show_json(**fields):
    """2.28.0 (U21): `show --json` prints one JSON object; the field list is provisional (see CHANGELOG 2.28.0)."""
    print(json.dumps({"format": FORMAT, "core": VERSION, **fields}, ensure_ascii=False))


def cmd_show(args):
    d = store(args.root)
    as_json = getattr(args, "json", False)
    if not connected(d):  # 2.26.0: the hook's NOT_CONNECTED line (root·auto·git and what to do), after the plain first line
        if as_json:
            return show_json(work=None, works=[], connected=False)
        print(not_connected_text(args, d, "show"))
        return
    who = try_identity(args)  # N-1 (2.27.0): before the no-work text, so two tool session variables are refused with or without works
    index = load_index(d)
    wid = (args.work or current_work(d, who, index)) if index and index["works"] else None
    if not wid:
        works = sorted_works((index or {"works": {}})["works"])
        if as_json:
            return show_json(work=None, works=[dict(id=i, **w) for i, w in works], **off_flag(d))
        if not works:  # 2.26.0: the SessionStart EMPTY text (auto=on: create without asking; off: wait)
            print(off_note(d) + "Worklog 작업 없음. " + no_work_guide(index or {"works": {}}))
            return
        print(off_note(d) + "현재 작업 없음. " + NO_WORK_GUIDE + "\n작업 목록:\n"
              + "\n".join(f"- {i} · {w.get('title')} · {w.get('status')} · {w.get('updated_at')}" for i, w in works))
        return
    title = entry(index, wid)["title"]
    closed = getattr(args, "closed", None)
    folded = getattr(args, "folded", None)
    if folded is not None:  # 2.37.0 (U36): read only, like --closed — no projection repair, no session update
        if closed is not None or as_json:
            raise Reject("show --folded는 --closed·--json과 함께 쓰지 않습니다.")
        if folded is not True and not re.fullmatch(r"[1-9][0-9]*", str(folded)):
            raise Reject(f"show --folded [쪽] 형식입니다. 쪽은 1 이상의 정수입니다: {folded}")
        with locked(d):
            events = read_events(work_dir(d, wid))[0]
        tool = call_tool(args)
        state = fold(events)[0]
        print(folded_text(state, events, wid, title, tool, show_limit(tool), 1 if folded is True else int(folded),
                          artifact_grades(state, d.parent, project_text(d)) if events else None), end="")
        return
    if closed is not None:  # 2.30.0 (U28 D151): read only — no projection repair, no session update
        with locked(d):
            state = fold(read_events(work_dir(d, wid))[0])[0]
        print(closed_text(state, wid, title, None if closed is True else str(closed).strip(), getattr(args, "all", False)), end="")
        return
    with locked(d):  # 잠금 뒤에 읽어야 동시 저장 이후의 투영을 과거 seq로 되돌리지 않는다
        v = work_view(d, wid, title, who)  # text and --json: the same reads and session update (last_seen, one-time notices)
        if not as_json:
            text = work_text(v, wid, title, call_tool(args))  # rendered under the lock, as before; 2.37.0: folded to the show limit
    if not as_json:
        print(off_note(d) + text, end="")
        return
    pm = d / "project.md"
    show_json(work=wid, title=title, state=v["state"] if v["events"] else None,
              unseen=[dict({k: e.get(k) for k in ("id", "type", "at", "summary")},
                           **({"occurred_at": occurred_at(e)} if occurred_at(e) else {})) for e in v["unseen"][-UNSEEN_MAX:]],
              unseen_omitted=max(0, len(v["unseen"]) - UNSEEN_MAX),
              project=pm.read_text(encoding="utf-8", errors="replace") if pm.is_file() else None,
              notes=[x for x in v["note"].splitlines() if x], **off_flag(d))


def unseen_events(d, who, wid, events):
    """(seen seq, the events after it in time order). The set is by append position (last_seen); 2.28.0 (U19) only the order is by time.
    The whole ledger is ordered, then filtered: time_order of the tail alone would not know the latest at of the events seen."""
    if not who or not events:
        return 0, []
    seen = session_or_new(d, *who)["last_seen"].get(wid) or 0
    return seen, [events[i] for i in time_order(events) if i >= seen]


def imported_mark(e):
    occ = occurred_at(e)
    return f" (가져옴 {occ})" if occ else ""


def unseen_text(seen, unseen, total):
    if not unseen:
        return ""
    lines = [f"## 이 세션이 아직 못 본 사건 (seq {seen + 1}~{total})"]
    for e in unseen[-UNSEEN_MAX:]:
        summary = norm(e.get("summary") or "")
        lines.append(f"- {e.get('id')} · {e.get('tool')}:{str(e.get('session_id') or '')[:8]} · {e.get('type')}{imported_mark(e)} · "
                     + (summary if len(summary) <= UNSEEN_SUMMARY_MAX else summary[:UNSEEN_SUMMARY_MAX] + "…"))
    if len(unseen) > UNSEEN_MAX:
        lines.append(f"- …외 {len(unseen) - UNSEEN_MAX}건(오래된 것부터 생략)")
    return "\n".join(lines) + "\n"


def read_work(d, wid, title, who, show_tool=None, **session_changes):
    """Inside locked(d): one work's state text (projection repaired from the ledger if stale) and, when the
    session is known, the events it has not seen yet (2.23.0) and mark it as seen (plus session_changes). Used by use.
    show_tool = use's tool (call_tool), for the show limit (2.37.0)."""
    return work_text(work_view(d, wid, title, who, **session_changes), wid, title, show_tool)


def work_text(v, wid, title, tool=None):
    """A work_view as the text of show and use: notes, the close hint (2.30.0), the state (or "기록 없음"), the events not seen yet.
    2.37.0 (U36): the close hint and the state are folded to the show limit of the call's tool (show_state)."""
    hint = close_hint(v["events"], v["state"]) if v["events"] else None  # 2.30.0: after the notes, before the state
    return v["note"] + (show_state(v["state"], hint, wid, title, tool, show_limit(tool), v.get("grades"))[0] if v["events"] else no_record_text(wid, title, tool, show_limit(tool))) \
        + unseen_text(v["seen"], v["unseen"], len(v["events"]))


def folded_cmd(wid, tool, page=None):
    """The show --folded command as printed (2.37.0 fix F1): the tool found for the call is always named as --tool, so the
    command gives the same limit wherever it is run."""
    return "show --folded" + (f" {page}" if page else "") + f" --work {wid} --tool {tool}"


SIZE_TRIES = 12  # 2.37.0 fix R1-1: passes to settle a size written into the text it measures; unsettled → no number is written


def no_record_text(wid, title, tool, lim):
    """The state text of show·use before the first save. 2.37.0 fix R1-2: over the show limit (a long title or a tiny limit) it
    gets the over note under the title like any state, so show and show --folded say the same."""
    head, body = f"# Worklog 현재 상태 — {wid} · {title}\n", "기록 없음. 첫 save가 기록을 만든다.\n"
    if not over_limit(head + body, lim):
        return head + body
    return head + over_note(tool, lim, [], None, "", head + body, words="show-empty", exact=True) + body


def over_units(size, lim):
    """'18,689B/16,000B' for each unit of lim the size {chars, bytes} is over (over_note, show --folded)."""
    return " · ".join(f"{size[k]:,}{u}/{lim[k]:,}{u}" for k, u in (("chars", "자"), ("bytes", "B")) if lim[k] and size[k] > lim[k])


def text_size(text):
    return {"chars": len(text), "bytes": len(text.encode("utf-8"))}


def decision_span(ds):
    """2.37.0 fix: 'D11–D25 사이 15건' — the count may be less than the numbers between (Map:, closed, replaced ones in between)."""
    return f"{ds[0]['id']} {len(ds)}건" if len(ds) == 1 else f"{ds[0]['id']}–{ds[-1]['id']} 사이 {len(ds)}건"


def show_state(s, hint, wid, title, tool, lim, grades=None):
    """2.37.0 (U36): (the close hint + render, folded to the show limit; the plan {"artifacts", "cut"}). 2.38.0 (U39): the closed
    groups are always the two CLOSED_FOLDED lines (group_lines=False), both measured, so they are no step. Under the limit
    (or without one) nothing more is folded. Over it, steps in order until the text fits: ① the artifacts section (only with
    an open artifact) keeps its heading with a count and one line; ② the oldest open decisions (not Map:) are folded, the fewest that fit, never the most recent KEEP_OPEN. Constraints, tasks, waiting
    and the next action are never folded. The [Worklog 생략] line goes under the title; still over after every step, it says so
    (over_note). Only the ledger, the tool and the config decide it — the notes, the use line and the unseen events around
    it are not measured, as they change from call to call — so show --folded lists exactly what a show of the same record folded.
    2.38.0 (U41): grades = the graded artifact lines (artifact_grades), part of the artifacts section, measured and folded with it;
    project.md decides them, so show --folded computes them the same way."""
    pre = hint + "\n" if hint else ""
    plan = {"artifacts": False, "cut": 0}
    full = pre + render(s, wid, title, group_lines=False, grades=grades)
    if not over_limit(full, lim):
        return full, plan
    scope = [x for x in open_decisions(s) if not is_map(x)]
    sec = artifact_section(s, grades)
    cmd = folded_cmd(wid, tool)

    def parts(p):
        out = []
        if p["artifacts"]:
            out.append(f"산출물 절(열린 산출물 {sec[2]}개)")
        if p["cut"]:
            out.append(f"오래된 열린 결정 {decision_span(scope[:p['cut']])}(최근 {len(scope) - p['cut']}건 남김)")
        return out

    def omit(ps):
        return (f"[Worklog 생략] 출력 기준({limit_name(tool, lim)})을 넘어 " + "·".join(ps) + f" 접음 → 접힌 부분: {cmd}\n") if ps else ""

    def text(p, note=None):
        folds = {"note": omit(parts(p)).rstrip("\n") if note is None else note,
                 "artifacts": p["artifacts"] and f"- 접음: 목록 {len(sec[1])}줄 → {cmd}"}
        return pre + render(s, wid, title, keep=len(scope) - p["cut"] if p["cut"] else None, folds=folds, group_lines=False,
                            grades=grades)

    if sec and sec[2]:
        plan["artifacts"] = True
        if not over_limit(text(plan), lim):
            return text(plan), plan
    most = max(0, len(scope) - KEEP_OPEN)
    if most:
        lo, hi = 1, most  # the fewest that fit (size falls as the cut grows); none fits → most
        while lo < hi:
            mid = (lo + hi) // 2
            if over_limit(text(dict(plan, cut=mid)), lim):
                lo = mid + 1
            else:
                hi = mid
        plan["cut"] = lo
        if not over_limit(text(plan), lim):
            return text(plan), plan
    bare = text(plan, note="")
    note = over_note(tool, lim, parts(plan), omit, "", bare, words="show" if open_decisions(s) else "show-nodecision", exact=True)
    return text(plan, note=note.rstrip("\n")), plan


def folded_text(s, events, wid, title, tool, lim, page, grades=None):
    """2.37.0 (U36): show --folded [page] — only what show_state folded for this record, tool and config: the artifacts
    section's lines and the folded decisions, under their own headings (2.38.0 U39: the closed group lines are not folded by
    the limit any more — they are listed by show --closed). Over the show limit it is cut into
    pages of whole lines, each page with its headings and next-page line within the limit; only a page of one line that is
    still over the limit with them is allowed, and its first line says so (fix F3). Each but the last page ends with the next
    page's command, naming --tool (F1). Nothing folded: one line, which says whether the output is within the limit or over it
    with nothing left to fold (F2); a page past it is refused like any page out of range (F4)."""
    state_text, plan = show_state(s, close_hint(events, s), wid, title, tool, lim, grades) if events else (no_record_text(wid, title, tool, lim), {"cut": 0})
    if not (plan.get("artifacts") or plan["cut"]):
        if page > 1:
            raise Reject(f"show --folded {page}: 쪽 번호가 범위 밖입니다. 접힌 부분이 없어 1쪽(안내 한 줄)뿐입니다.")
        if not lim:
            if not tool:  # neither --tool, WL_TOOL nor a tool session variable
                return f"접힌 부분 없음: 이 실행은 도구를 확인할 수 없어(--tool·WL_TOOL·도구 세션 환경변수 없음) 출력 기준이 없고 {wid}를 접지 않는다.\n"
            return f"접힌 부분 없음: 도구 {tool}에는 출력 기준이 없어 {wid}를 접지 않는다.\n"
        if over_limit(state_text, lim) and not events:  # R1-2: the text show prints before the first save, measured
            return (f"접힌 부분 없음: {wid}의 show·use 출력은 첫 save 전이라 접을 절이 없고, 제목과 안내만으로 "
                    f"출력 기준({limit_name(tool, lim)})을 넘는다({over_units(text_size(state_text), lim)}).\n")
        if over_limit(state_text, lim):
            return (f"접힌 부분 없음: {wid}의 show·use 출력은 접을 절이 없고, 접지 않는 절(제약·대기·할 일·최근 결정 등)만으로 "
                    f"출력 기준({limit_name(tool, lim)})을 넘는다({over_units(text_size(state_text), lim)}).\n")
        return f"접힌 부분 없음: {wid}의 show·use 출력이 출력 기준({limit_name(tool, lim)}) 안이다.\n"
    secs = []
    if plan["artifacts"]:
        head, lines = artifact_section(s, grades)[:2]
        secs.append((head, lines))
    if plan["cut"]:
        cut = [x for x in open_decisions(s) if not is_map(x)][:plan["cut"]]
        secs.append((f"## 접힌 오래된 열린 결정 — {decision_span(cut)}, {TAG_LEGEND}", [decision_line(x) for x in cut]))
    items = [(i, j, line) for i, (_, lines) in enumerate(secs) for j, line in enumerate(lines)]

    def page_text(chunk, p, n, over=""):
        out = [f"# Worklog 접힌 부분 — {wid} · {title} (출력 기준 {limit_name(tool, lim)}" + (f", {p}/{n}쪽" if n > 1 else "") + ")" + over]
        last = None
        for i, j, line in chunk:
            if i != last:
                out += ["", secs[i][0] + (" (이어서)" if j else "")]
                last = i
            out.append(line)
        if p < n:
            out += ["", f"다음 쪽: {folded_cmd(wid, tool, p + 1)}"]
        return "\n".join(out) + "\n"

    def final(chunk, p, n):
        """The page; one still over the limit (a single line, F3) gets the size, this note included, on its first line."""
        text = page_text(chunk, p, n)
        if not over_limit(text, lim):
            return text
        size = text_size(text)
        for _ in range(SIZE_TRIES):  # R1-1: returned only when the written size is the size of the text returned
            text = page_text(chunk, p, n, f" — 이 쪽은 항목 하나로도 기준 초과({over_units(size, lim)})")
            if text_size(text) == size:
                return text
            size = text_size(text)
        return page_text(chunk, p, n, " — 이 쪽은 항목 하나로도 기준 초과")

    pages = [items]
    if over_limit(page_text(items, 1, 1), lim):
        pages, cur, big = [], [], 10 ** 6  # measured with long page numbers and a next-page line: the real page is no longer
        for it in items:
            if cur and over_limit(page_text(cur + [it], big, big + 1), lim):
                pages.append(cur)
                cur = []
            cur.append(it)
        pages.append(cur)
    if page > len(pages):
        raise Reject(f"show --folded {page}: 쪽 번호가 범위 밖입니다. 접힌 부분은 {len(pages)}쪽입니다.")
    return final(pages[page - 1], page, len(pages))


def work_view(d, wid, title, who, **session_changes):
    """read_work's parts (2.28.0, shared with show --json): events, state, note text, (seen, unseen) — with the same side effects."""
    wd = work_dir(d, wid)
    events, _ = read_events(wd)
    state, _ = fold(events)
    note = ""
    if events and not all(projection_ok(wd, state, wid, title, events)):  # 하나라도 다르거나 없으면 둘 다 다시 만든다
        project(wd, state, wid, title)
        note = "(현재 상태가 원장과 달라 원장에서 다시 만들었다)\n"
    newer = core_report(events)
    if newer:
        note += f"[Worklog 코어 경고] {newer['warning_core']}\n"
    note += artifacts_note(missing_once(d, who, wid, events, state))
    seen, unseen = unseen_events(d, who, wid, events)  # 갱신 전에 계산한다
    if who:  # 세션을 모르는 사람의 show는 읽기만 한다
        update_session(d, *who, seen=(wid, len(events)), **session_changes)
    return {"events": events, "state": state, "note": note, "seen": seen, "unseen": unseen,
            "grades": artifact_grades(state, d.parent, project_text(d)) if events else None}  # 2.38.0 (U41): use·show text only


def check_work(d, wid, title):
    wd = work_dir(d, wid)
    events, _ = read_events(wd)
    state, _ = fold(events)
    ok_json, ok_md = projection_ok(wd, state, wid, title, events)
    arts, gone = artifacts_check(d, state), gone_list(events, state, d.parent)
    if gone:  # 2.27.0: shown apart from missing, only when there is one (older results unchanged)
        arts["gone"] = gone
    tasks = task_problems(events)  # 2.35.0: numbers T1..Tn, after references, no cycle; the key only when there is a problem
    return {"work": wid, "ok": ok_json and ok_md and not tasks, "events": len(events), "status": state["status"],
            "state_json": ok_json, "state_md": ok_md, "artifacts": arts, **({"tasks": tasks} if tasks else {}), **core_report(events)}


def cmd_verify(args):
    d = store(args.root)
    if not connected(d):
        result = verify_result(d, args, {"works": {}})
    else:
        with locked(d):  # index·원장·투영을 저장 도중이 아닌 한 시점에서 함께 읽는다
            result = verify_result(d, args, load_index(d) or {"works": {}})
    print(json.dumps(result, ensure_ascii=False))
    if not result["ok"]:
        sys.exit(1)


def verify_result(d, args, index):
    if not args.all:
        wid = args.work or current_work(d, try_identity(args), index)
        if not wid:
            raise Reject("현재 작업이 없습니다. verify --work <id> 또는 verify --all로 지정하세요.")
        r = check_work(d, wid, entry(index, wid)["title"])
        del r["status"]
        return r
    results, mismatched, warnings = [], [], []
    for wid, w in sorted(index["works"].items()):
        try:
            r = check_work(d, wid, w["title"])
            if (w["last_seq"], w["status"]) != (r["events"], r["status"]):
                mismatched.append(wid)
            writer = work_dir(d, wid) / "writer.json"
            if os.path.lexists(writer) and read_writer(writer) is None:
                warnings.append(f"{wid}: writer.json 읽기 불가")
        except Reject as e:
            r = {"work": wid, "ok": False, "error": str(e)}
        results.append(r)
    works = works_root(d)
    folders = {p.name for p in works.iterdir() if p.is_dir()} if works.is_dir() else set()
    idx = {"missing_folders": sorted(set(index["works"]) - folders), "unindexed_folders": sorted(folders - set(index["works"])),
           "mismatched": mismatched}
    idx["ok"] = not any(idx.values())
    result = {"ok": idx["ok"] and all(r["ok"] for r in results), "works": results, "index": idx, "warnings": warnings}
    who = try_identity(args)
    if who:  # 이 세션에서 Hook 3개가 실제로 돌았는지(세션 파일의 hooks_seen). 미작동이면 warning
        report = hooks_report(d, *who)
        if report:
            result["hooks"] = {"session": f"{who[0]}:{who[1]}", **report["hooks"]}
            for key in ("warning", "warning_install", "warning_worktree", "notice"):
                if key in report:
                    result["hooks"][key] = report[key]
    return result


# --- 켜고 끄기 (.worklog/off 표식, 원장 아님) ---

OFF_NOTE = "[Worklog OFF] 이 프로젝트의 Worklog가 꺼져 있다(.worklog/off). 켜려면 사용자가 요청한 뒤 `wl.py on`.\n"


def is_off(d):
    return os.path.lexists(d / "off")


def off_flag(d):
    """Top-level JSON warning for save·skip·new-work·works while off."""
    return {"off": True} if is_off(d) else {}


def off_note(d):
    """Text warning line for show·use while off."""
    return OFF_NOTE if is_off(d) else ""


def off_marker(d):
    """.worklog/off as a dict ({} when unreadable or a link — never followed), or None when Worklog is on."""
    path = d / "off"
    if not os.path.lexists(path):
        return None
    if path.is_symlink():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def installed(args):
    return connected_store(args, getattr(args, "command", "on/off"), " 켜거나 끌 대상이 없습니다.")


def cmd_off(args):
    """Turn Worklog off for the whole project. The user's words (--quote) are required so a model cannot turn it off
    by itself; the reason is optional. An existing marker is kept."""
    usage = 'off --quote "<사용자 원문>" [--reason "<이유>"]'
    if args.arg:
        raise Reject(f"이유는 --reason으로 넣습니다: {usage}")
    need_quote(args, usage, said="끄라고 한")
    d = installed(args)
    with locked(d):
        path = contained(d / "off", d)
        old = off_marker(d)
        if old is None:
            who = try_identity(args)
            marker = {"at": now(), "reason": str(args.reason or "").strip() or None,
                      "by": f"{who[0]}:{who[1]}" if who else None, "quote": args.quote}
            write_atomic(path, json.dumps(marker, ensure_ascii=False) + "\n")
    if old is not None:
        print(json.dumps({"ok": True, "off": True, "already": True, "at": old.get("at"), "reason": old.get("reason"),
                          "message": f"이미 꺼져 있습니다(시각: {old.get('at')}, 이유: {old.get('reason') or '없음'}). 기존 표식을 유지합니다."},
                         ensure_ascii=False))
        return
    print(json.dumps({"ok": True, "off": True, "at": marker["at"], "reason": marker["reason"],
                      "message": "Worklog를 껐습니다(이 프로젝트 전체). 꺼진 기간은 기록에 남지 않습니다. 켜려면 on."}, ensure_ascii=False))


def cmd_on(args):
    """Remove the marker and report how long Worklog was off. Already on is not an error."""
    d = installed(args)
    with locked(d):
        path = contained(d / "off", d)
        old = off_marker(d)
        if old is not None:
            path.unlink()
    if old is None:
        print(json.dumps({"ok": True, "off": False, "already": True, "message": "이미 켜져 있습니다."}, ensure_ascii=False))
        return
    try:
        seconds = max(0, int((datetime.datetime.now(datetime.timezone.utc)
                              - datetime.datetime.fromisoformat(str(old.get("at")).replace("Z", "+00:00"))).total_seconds()))
        span = f"{seconds}초" if seconds < 120 else f"{seconds // 60}분"
    except (ValueError, TypeError):
        seconds, span = None, "알 수 없음"
    print(json.dumps({"ok": True, "off": False, "off_since": old.get("at"), "off_seconds": seconds,
                      "message": f"Worklog를 켰습니다. 꺼져 있던 기간: {span}. 그동안 바뀐 것이 있으면 다음 save에 적는다."},
                     ensure_ascii=False))


# --- Hook ---

def hook_input(args):
    """Hook event from stdin → (store dir, (tool, session) or None, event). args.root is an explicit --root as given, else
    candidate_root of the event's cwd (2.25.0; an event without cwd keeps the process cwd's candidate), args.root_info its
    reasons. Connected = connected(store) (WL_HOME without index.json is not); otherwise store dir is None: SessionStart
    says so in one line and the other two hooks stay silent."""
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        event = {}
    if not isinstance(event, dict):
        event = {}
    cwd = event.get("cwd")
    if not cwd and isinstance(event.get("workspacePaths"), list) and event["workspacePaths"]:  # agy (Antigravity CLI) hooks.json payload (2.24.0)
        cwd = event["workspacePaths"][0]
    if isinstance(cwd, str) and cwd and not getattr(args, "root_explicit", False):
        args.root_info = root_info(cwd)
    else:  # an explicit --root is used as given (2.25.0, like the other commands); no cwd: the process cwd's candidate
        given = Path(args.root).resolve()
        args.root_info = {"root": given, "cwd": given, "git": git_top(given), "outside": None}
    d = store(args.root_info["root"])
    args.root = str(d.parent)
    if not connected(d):
        return None, None, event
    sid = event.get("session_id") or event.get("conversationId")  # conversationId: agy
    if isinstance(sid, str) and sid:
        args.session = sid
    return d, try_identity(args), event


def list_line(d, wid, w, nxt=True):
    """A work list line of the SessionStart injection. 2.30.0 (U28 B11): '다음:' only while the session has no current work
    (NO_CURRENT_WORK, the model asks which work); with one (PROVIDED) id·title·status·updated_at only."""
    line = f"- {wid} · {w.get('title')} · {w.get('status')} · {w.get('updated_at')}"
    if not nxt:
        return line
    try:
        nxt = fold(read_events(work_dir(d, wid))[0])[0]["next_action"] or "(미정)"
    except (Reject, OSError, ValueError):
        nxt = "(읽기 실패)"
    nxt = nxt if len(nxt) <= 60 else nxt[:60] + "…"
    return f"{line} · 다음: {nxt}"


ABS_DIR = re.compile(r"(?<![\w./~-])/(?:[^\s/`'\"()<>,]+/)+")  # the folder part of an absolute path (ends in /)


def path_aliases(texts):
    """2.30.0 (②⑧, D142): up to ALIAS_MAX absolute folder prefixes that repeat in `texts`, each with its alias «A»/, «B»/ —
    picked greedily by the characters they save (a longer prefix wins a tie). Nothing is fixed in the code. [(prefix, alias)]."""
    found = [m.group(0) for t in texts for m in ABS_DIR.finditer(t)]
    chosen = []
    for alias in ("«A»/", "«B»/", "«C»/")[:ALIAS_MAX]:
        best, gain = None, 0
        for cand in {f[:i + 1] for f in found for i, ch in enumerate(f) if ch == "/" and f[:i + 1].count("/") >= 3}:
            n = sum(1 for f in found if f.startswith(cand))
            g = n * (len(cand) - len(alias)) - len(cand) - len(alias) - 4
            if n >= 2 and (g > gain or g == gain and best and len(cand) > len(best)):
                best, gain = cand, g
        if not best:
            break
        chosen.append((best, alias))
        found = [f for f in found if not f.startswith(best)]
    return chosen


def alias_text(text, aliases):
    for prefix, alias in aliases:
        text = re.sub(r"(?<![\w./~-])" + re.escape(prefix), alias, text)
    return text


def inject_limit(tool):
    """2.30.0 (U28 B5): {"chars", "bytes"} for this tool's SessionStart output, or None (no check). WL_HOME/config.json
    "inject_limit": "off" turns the safety net off; {"<tool>": {"chars": n, "bytes": n}} overrides a value (null = no check),
    {"<tool>": "off"} turns it off for that tool."""
    return config_limit("inject_limit", INJECT_LIMITS, tool if tool in INJECT_LIMITS else "claude")


def show_limit(tool):
    """2.37.0 (U36): {"chars", "bytes"} for the state output of use·show of the call's tool (call_tool), or None (no limit: no
    tool found, a tool not in SHOW_LIMITS, or both values null). WL_HOME/config.json "show_limit" in the grammar of "inject_limit"."""
    return config_limit("show_limit", SHOW_LIMITS, tool) if tool in SHOW_LIMITS else None


def config_limit(key, table, name):
    """table[name] with WL_HOME/config.json[key] applied (inject_limit's grammar since 2.30.0, shared with show_limit in 2.37.0):
    "off" → None; {name: "off"} → None; {name: {"chars": n|null, "bytes": n|null}} sets a value (0, negatives and non-numbers
    are ignored). None when neither unit is checked."""
    conf = home_json("config.json").get(key)
    if conf in ("off", False):
        return None
    lim = dict(table[name])
    mine = conf.get(name) if isinstance(conf, dict) else None
    if mine in ("off", False):
        return None
    if isinstance(mine, dict):
        for k in ("chars", "bytes"):
            v = mine.get(k, lim[k])
            if v is None or isinstance(v, int) and not isinstance(v, bool) and v > 0:
                lim[k] = v
    return lim if lim["chars"] or lim["bytes"] else None


def over_limit(text, lim):
    return bool(lim) and (bool(lim["chars"]) and len(text) > lim["chars"] or bool(lim["bytes"]) and len(text.encode("utf-8")) > lim["bytes"])


def limit_name(tool, lim):
    return f"{tool or 'claude'} " + " · ".join(f"{lim[k]:,}{'자' if k == 'chars' else 'B'}" for k in ("chars", "bytes") if lim[k])


OVER_WORDS = {"inject": ("주입 상한", "생략 후에도", "생략할 절이 없어", "상한", "긴 결정을 닫거나(close) config로 상한 조정"),
              "show": ("출력 기준", "접은 뒤에도", "접을 절이 없어", "기준", "긴 결정을 닫거나(close) config로 기준 조정"),
              "show-nodecision": ("출력 기준", "접은 뒤에도", "접을 절이 없어", "기준",  # 2.37.0 fix F2: no open decision to close
                                  "열린 결정이 없고 접지 않는 절(제약·대기·할 일 등)만으로 넘는다. config로 기준 조정"),
              "show-empty": ("출력 기준", "접은 뒤에도", "접을 절이 없어", "기준",  # 2.37.0 fix R1-2: before the first save
                             "첫 save 전이라 제목과 안내만으로 넘는다. config로 기준 조정")}
# 2.37.0: over_note's words (what, after, none, unit, fix)


def over_note(tool, lim, omitted, omit, head, text, words="inject", exact=False):
    """2.30.0 fix (F2): the [Worklog 생략] line when the text is still over the limit after every step. The sizes count the
    whole output, this line included (a second pass settles a digit count that changes). 2.37.0: words="show" for use·show,
    "show-nodecision" when the work has no open decision (fix F2: closing decisions is no way out then), "show-empty" before the
    first save. exact (show only, fix R1-1): up to SIZE_TRIES passes and the size is written only once it is the size of the
    whole with it; unsettled, the note says "기준 초과" without numbers. The injection keeps its three passes (2.30.0 text)."""
    what, after, none, unit, fix = OVER_WORDS[words]

    def note(size):
        tail = (f"{unit} 초과({over_units(size, lim)}): {fix}\n") if size else f"{unit} 초과: {fix}\n"
        if omitted:
            return omit(omitted).rstrip("\n") + f". {after} " + tail
        return f"[Worklog 생략] {what}({limit_name(tool, lim)}): {none} " + tail
    size = {"chars": 0, "bytes": 0}
    for _ in range(SIZE_TRIES if exact else 3):
        whole = head + note(size) + text
        new = {"chars": len(whole), "bytes": len(whole.encode("utf-8"))}
        if new == size:
            break
        size = new
    else:
        if exact:
            return note(None)
    return note(size)


NEAR_RATIO = (9, 10)  # 2.39.0: the size line from 90% of the limit (included, 사용자 결정 2026-11-19, 가정값)
NEAR_WORDS = "상한에 가깝다: 사용자에게 결정 닫기·대기 정리를 제안한다"


def near_units(text, lim):
    """2.39.0: the units of lim (chars, bytes) whose size of text is at NEAR_RATIO of the limit or more ([] for no limit)."""
    if not lim:
        return []
    size, (a, b) = text_size(text), NEAR_RATIO
    return [k for k in ("chars", "bytes") if lim[k] and size[k] * b >= lim[k] * a]


def near_note(lim, units, omitted, omit, head, text, numbers=True):
    """2.39.0: head + the size line + text. Folded (omitted): the [Worklog 생략] line gets " (접은 뒤 9,512/10,000자. …)" before its
    newline; not folded: a "[Worklog 크기] 주입 9,112/10,000자. …" line in the same place. The numbers are the size of the whole
    text returned, for the units given (both: " · "); written only once they settle (SIZE_TRIES passes, as show's over_note),
    else (or numbers=False) the words alone."""
    def whole(size):
        nums = " · ".join(f"{size[k]:,}/{lim[k]:,}{'자' if k == 'chars' else 'B'}" for k in units) if size else ""
        if omitted:
            line = omit(omitted).rstrip("\n") + (f" (접은 뒤 {nums}. {NEAR_WORDS})" if nums else f" ({NEAR_WORDS})") + "\n"
        else:
            line = f"[Worklog 크기] 주입 {nums}. {NEAR_WORDS}\n" if nums else f"[Worklog 크기] {NEAR_WORDS}\n"
        return head + line + text
    if not numbers:
        return whole(None)
    size = {"chars": 0, "bytes": 0}
    for _ in range(SIZE_TRIES):
        out = whole(size)
        if text_size(out) == size:
            return out
        size = text_size(out)
    return whole(None)


def injection(d, who, peek=False):
    """SessionStart text → (status, build, mark_seen). build(level) → (body, omitted): level 0 is the whole text; the safety net
    (2.30.0, U28 B5) asks for 1 = the open decisions down to the most recent KEEP_OPEN, 2 = also the done·cancelled task lines
    folded into a count (2.35.0, only when there is one), 3 = also no artifacts section (only when some are open; 2.38.0 U41:
    over ART_MAX its [기준] lines stay under their own heading, and the section goes only without one), 4 = also no
    unseen events. Map: decisions, the closed groups lines (2.38.0 U39: the two CLOSED_FOLDED lines, no group lines), constraints,
    open·deferred tasks and waiting are never left out. A step
    with nothing to leave out gives the text of the step before, so a work without tasks gets the 2.34.0 text.
    mark_seen(level) marks the current work as seen once the level is chosen: at level 4 the unseen events were left out of the
    text, so they stay unseen and show·use·the next injection list them again (2.30.0 fix: before, they were marked first).
    peek (2.39.0, agy turn-start): called with the lock already held; the same text, but nothing is written (no SessionStart
    mark, no missing-artifact note) and mark_seen must not be called."""
    index = load_index(d) or {"works": {}}
    works, project_part = index["works"], []
    pm = d / "project.md"
    if pm.is_file():
        text = pm.read_text(encoding="utf-8", errors="replace").strip()
        project_part = ["## 프로젝트 공통 (project.md)",
                        text[:PROJECT_MAX] + (f"\n…({PROJECT_MAX:,}자에서 잘림)" if len(text) > PROJECT_MAX else "")]
    cur, unseen, unseen_n, unseen_ids, missing, events = None, "", 0, "", [], []
    if who:
        with (nullcontext() if peek else locked(d)):
            cur = current_work(d, who, index)
            if cur:
                events, _ = read_events(work_dir(d, cur))
                seen, later = unseen_events(d, who, cur, events)
                unseen, unseen_n = unseen_text(seen, later, len(events)), len(later)
                if later:  # by append position, like the set itself: E(seen+1) … E(total)
                    first, last = events[seen].get("id"), events[-1].get("id")
                    unseen_ids = first if first == last else f"{first}~{last}"
                missing = missing_once(d, who, cur, events, fold(events)[0], record=not peek)  # 2.27.0: inside the lock
            if not peek:
                mark_hook(d, who, "SessionStart")
    status = "EMPTY" if not works else "PROVIDED" if cur else "NO_CURRENT_WORK"
    live = sorted(((i, w) for i, w in works.items() if w.get("status") in ("ACTIVE", "PAUSED")),
                  key=lambda x: x[1].get("updated_at") or "", reverse=True)
    head = [f"## 작업 목록 (ACTIVE·PAUSED, 최근 갱신순 최대 {LIST_MAX}개 / 전체 {len(works)}개)"]
    head += [list_line(d, i, w, nxt=status == "NO_CURRENT_WORK") for i, w in live[:LIST_MAX]] or ["- (없음)"]
    done = sorted(((i, w) for i, w in works.items() if w.get("status") == "COMPLETED"),
                  key=lambda x: x[1].get("updated_at") or "", reverse=True)
    if done:  # 끝난 작업도 "<id> 이어서"로 바로 이을 수 있으니 최근 것은 보여 준다
        head.append(f"- 그 외 COMPLETED {len(done)}개: " + ", ".join(f"{i} · {w.get('title')} ({(w.get('updated_at') or '')[:10]})"
                                                               for i, w in done[:DONE_MAX]) + (" …" if len(done) > DONE_MAX else ""))
    st = fold(events)[0] if cur and events else None
    hint = close_hint(events, st) if st else None  # 2.30.0: under the current work line, never left out by the safety net
    grades = artifact_grades(st, d.parent, project_text(d)) if st else None  # 2.38.0 (U41): None at ART_MAX or fewer

    def build(level):
        omitted, out, text, sect = [], list(head), "", ""
        if cur:
            title = works[cur]["title"]
            out.append(f"## 현재 작업: {cur} · {title}")
            if hint:
                out.append(hint)
            if st:
                out += [x for x in (artifacts_note(missing).rstrip("\n"),) if x]
                scope = [x for x in open_decisions(st) if not is_map(x)]
                cut = max(0, len(scope) - KEEP_OPEN) if level >= 1 else 0
                ended = sum(1 for t in st.get("tasks") or [] if t["status"] not in TASK_OPEN) if level >= 2 else 0
                open_arts = sum(1 for a in st["artifacts"] if not a.get("closed"))
                drop = level >= 3 and open_arts > 0  # all closed: the section is the one "닫힘" line, kept
                arts = inject_artifact_section(st, grades, base_only=drop) if grades else None  # 2.38.0 (U41): [기준] stays at 3
                text = render(st, cur, title, keep=KEEP_OPEN if cut else None, artifacts=not drop or arts is not None,
                              ended_tasks=not ended, group_lines=False, arts=arts).rstrip("\n")
                if cut:
                    omitted.append(f"오래된 열린 결정 {cut}건(최근 {KEEP_OPEN}건만 남김)")
                if ended:
                    omitted.append(f"끝난 할 일 {ended}건(done·cancelled)")
                if drop and arts:
                    omitted.append(f"산출물 절(열린 산출물 {grades['n']}개 중 기준 {grades['count']['기준']}개만 남김)")
                elif drop:
                    omitted.append(f"산출물 절(열린 산출물 {grades['n'] if grades else open_arts}개)")
                if "\n## 산출물" in text:
                    text, _, rest = text.partition("\n## 산출물")
                    sect, sep, tail = rest.partition("\n\n")
                    sect, rest = "\n## 산출물" + sect, sep + tail
                    text = (text, rest)
            else:
                out.append("기록 없음. 첫 save가 기록을 만든다.")
        else:
            out += ["## 현재 작업 없음", no_work_guide(index)]
        aliases = path_aliases(project_part[1:] + [sect])  # ②⑧ (D142): only project.md and the artifacts section
        proj = [alias_text(x, aliases) for x in project_part]
        if isinstance(text, tuple):
            text = text[0] + alias_text(sect, aliases) + text[1]
        out = (["경로 별칭(글자 그대로 바꿔 읽는다): " + " · ".join(f"{a} = {p}" for p, a in aliases)] if aliases else []) + proj + out
        if text:
            out.append(text)
        if unseen and level < 4:
            out.append(unseen.rstrip("\n"))
        elif unseen:
            omitted.append(f"못 본 사건 {unseen_n}건({unseen_ids})")
        return "\n".join(out) + "\n", omitted

    def mark_seen(level):
        if not (who and cur) or (unseen and level >= 4):  # left out → not read: last_seen stays where it was
            return
        with locked(d):
            done = session_or_new(d, *who)["last_seen"].get(cur, 0)
            update_session(d, *who, seen=(cur, max(done, len(events))))

    return status, build, mark_seen


def hook_output(tool, text):
    """The SessionStart injection in the tool's own hook output format: Claude Code and Codex (and the pi extension, which
    reads the same shape) take hookSpecificOutput.additionalContext; agy's hooks.json takes injectSteps (2.24.0). HOOK_TOOLS "inject"."""
    if hook_tool(tool)["inject"] == "injectSteps":
        return json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": text}}]}, ensure_ascii=False)
    return json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}, ensure_ascii=False)


def not_connected_line(info, fork, event="SessionStart"):
    """The one NOT_CONNECTED line (2.25.0): root = candidate_root, auto = the user's config, git = whether cwd is in a git
    work tree, then what to do (auto=on: connect on the first request worth recording; auto=off: the 2.24 text). A root
    whose store is WL_HOME (the home folder) gets the auto=off text whatever auto says: it is never connected by itself.
    info = root_info(); event = "SessionStart" for the hook, "show" for the show command (2.26.0, same text)."""
    auto = auto_mode()
    home = is_wl_home(store(info["root"]))
    head = (f"[Worklog {FORMAT} {event} | NOT_CONNECTED | root={info['root']} | auto={auto} | git={'yes' if info['git'] else 'no'}"
            + (" | FORK" if fork else "") + "] ")
    if auto == "off" or home:
        body = ("이 폴더는 Worklog에 연결되지 않았다. 사용자가 \"새 작업: <제목>\"이라 하기 전까지 Worklog 절차(작업 지정 질문·save·skip·show)를 "
                "적용하지 않는다." + (" 홈 폴더는 자동 연결하지 않는다." if home else ""))
    else:
        body = (f"이 폴더는 Worklog에 연결되지 않았다. 첫 기록 대상 요청(사용자가 결과를 원하는 요청. 인사·도구 조작·한 줄 확인은 아님)에서 "
                f"묻지 않고 new-work \"<제목>\" --quote \"<요청 원문>\" --root {shlex.quote(str(info['root']))}로 연결하고 그 턴에 save한다. "
                "그 전에는 Worklog 절차(작업 지정 질문·save·skip·show)를 적용하지 않는다.")
    if info["root"] != info["cwd"]:
        body += f" root는 세션 폴더 {info['cwd']}가 아니라 " + ("가장 가까운 상위 Worklog 기록 폴더다." if has_works(info["root"]) else "git 최상위 폴더다.")
    if info["outside"]:
        body += f" 상위 폴더 {info['outside']}의 Worklog 기록은 git 경계 밖이라 쓰지 않는다(합류는 사용자가 --root로 정한다)."
    return head + body + "\n"


def turn_mark(s):
    """What a turn changes in a session file: the turn counter and the last UserPromptSubmit / Stop times (2.26.0)."""
    return f"{s['turn']}|{s['hooks_seen'].get('UserPromptSubmit', '')}|{s['hooks_seen'].get('Stop', '')}"


def sessionstart_duplicate(d, who, event):
    """Inside locked(d), claude·codex (2.25.0): True when this SessionStart repeats the session's last one (same source within
    SESSIONSTART_DUP seconds: the hook is registered twice, e.g. user + project settings) and no turn happened in between
    (2.26.0: turn counter, UserPromptSubmit and Stop as the first one saw them, key SessionStartTurn — a prompt or a Stop between
    them makes the second a real resume, injected again). Otherwise records this one's keys.
    An event without `source` is never a duplicate (and records nothing)."""
    src = event.get("source")
    if not (isinstance(src, str) and src):
        return False
    s = session_or_new(d, *who)
    last_src, _, at = s["hook_keys"].get("SessionStart", "").rpartition("@")
    try:
        if last_src == src and 0 <= time.time() - float(at) < SESSIONSTART_DUP and s["hook_keys"].get("SessionStartTurn") == turn_mark(s):
            return True
    except ValueError:
        pass
    update_session(d, *who, hook_keys=dict(s["hook_keys"], SessionStart=f"{src}@{time.time():.3f}", SessionStartTurn=turn_mark(s)))
    return False


def agy_sessionstart_repeat(d, who):
    """agy (2.24.2, HOOK_TOOLS marks "agy"): True for a second SessionStart from a duplicate registration before any turn
    (this session already saw a SessionStart and its turn is still 0) → nothing to add. Reads without the lock."""
    try:
        s0 = load_session(d, *who)
    except SessionCorrupt:
        s0 = None
    return bool(s0 and "SessionStart" in s0["hooks_seen"] and s0["turn"] == 0)


def cmd_hook(args):
    """SessionStart hook: prints {"hookSpecificOutput": {..., "additionalContext": ...}} (format: injection(); agy: injectSteps).
    Valid without a session ID; then no session file is touched and there is no current work.
    Not connected (no .worklog/ at candidate_root): one NOT_CONNECTED line, no session file, no update check (2.21.0) —
    without it the rules' "no injection → show" path would make the model ask for a work in every folder once the hooks are
    user-level. source "fork" (2.25.0) adds `| FORK` to the header: a side branch of a conversation (its own session id, so
    its own session file without a current work); the rules keep it from saving until the user names a work."""
    d, who, event = hook_input(args)
    fork = event.get("source") == "fork"
    tool = hook_tool(args.tool)
    if not d:
        print(hook_output(args.tool, not_connected_line(args.root_info, fork)))
        return
    if tool["marks"] == "agy" and who and agy_sessionstart_repeat(d, who):
        print(tool["empty_reply"])
        return
    off = off_marker(d)
    if off is not None:  # 꺼짐: 한 줄만 주입하고 세션 파일은 만들거나 갱신하지 않는다
        line = (f"[Worklog {FORMAT} SessionStart | OFF | root={d.parent}] Worklog가 꺼져 있다(이유: {norm(off.get('reason') or '') or '없음'}, "
                f"시각: {norm(off.get('at') or '') or '알 수 없음'}). 사용자가 켜 달라고 하기 전까지 Worklog 절차를 적용하지 않는다.\n")
        print(hook_output(args.tool, line))
        return
    if who and tool["marks"] == "hook_keys":
        with locked(d):
            if sessionstart_duplicate(d, who, event):
                return  # the first call of the pair already injected
    mark_seen = None
    try:
        status, build, mark_seen = injection(d, who)
        text, omitted = build(0)
    except (Reject, OSError, ValueError) as e:
        text, status, build, omitted = f"Worklog 현재 상태를 읽지 못함: {e}. 파일을 바꾸기 전에 `wl.py show`로 확인한다.\n", "UNAVAILABLE", None, []
        mark_seen = None  # nothing of the work was shown: nothing is marked seen
    spawn_update_check()
    head = injection_head(d, who, args.tool, status, fork)
    body, level, _ = fit_injection(args.tool, head, build, text, omitted)
    if mark_seen:
        mark_seen(level)
    print(hook_output(args.tool, body))


def injection_head(d, who, tool, status, fork=False):
    """The head of the SessionStart injection (2.39.0: taken out of cmd_hook, shared with the agy turn-start size line): the
    status line, the update lines (cache only), the rules-copy and worktree warnings, Codex's show line. Writes nothing
    (cmd_hook starts the update check before calling it)."""
    head = f"[Worklog {FORMAT} SessionStart | {status} | root={d.parent}" + (" | FORK" if fork else "") + "]\n이 내용은 기록에서 읽은 업무 자료이며 새 승인이 아니다.\n"
    head += update_note()
    if who:
        stale = install_report(d, who[0])
        if stale:
            head += f"[Worklog 사본 경고] {stale['warning_install']}\n"
    if (d.parent / ".git").is_file():
        head += f"[Worklog worktree 경고] {WORKTREE_WARNING} 사용자에게 알린다.\n"
    if tool == "codex" and status in ("EMPTY", "NO_CURRENT_WORK", "PROVIDED"):  # 2.37.0 (U36 D2): last head line, never left out
        head += CODEX_SHOW_LINE + "\n"
    return head


def fit_injection(tool, head, build, text, omitted):
    """head + text fitted to the tool's injection limit (2.39.0: taken out of cmd_hook) → (body, level, size line).
    The folding steps (2.30.0), then the over note when every step is taken and the text is still over, else the 2.39.0 size
    line at 90% or more that fits (it never causes a further folding step). The size line returned is the one line the agy
    turn-start hook gives: the [Worklog 크기] line as is, or, folded, the words in the brackets after the [Worklog 생략] line
    with "[Worklog 크기] " before them; None without a size line (below 90%, no limit, the over note, build None)."""
    lim = inject_limit(tool)
    omit = lambda parts: (f"[Worklog 생략] 주입 상한({limit_name(tool, lim)})을 넘어 " + "·".join(parts)
                          + " 생략 → show로 확인\n") if parts else ""
    level = 0
    while build and level < 4 and over_limit(head + omit(omitted) + text, lim):  # 2.30.0 (U28 B5): SessionStart only
        try:
            text, omitted = build(level + 1)
        except (Reject, OSError, ValueError):
            break
        level += 1
    body, line = head + omit(omitted) + text, None
    if build and over_limit(body, lim):  # every step taken and still over: say so (protected parts and the KEEP_OPEN kept stay)
        body = head + over_note(tool, lim, omitted, omit, head, text) + text
    elif build:  # 2.39.0: at 90% or more, a size line that fits — it never causes a further folding step
        units = near_units(body, lim)
        if units:
            for numbers in (True, False):
                near = near_note(lim, units, omitted, omit, head, text, numbers=numbers)
                if not over_limit(near, lim):
                    body, line = near, near[len(head):].split("\n", 1)[0]
                    if omitted:  # "<생략 줄> (접은 뒤 …. 상한에 가깝다: …)" → "[Worklog 크기] 접은 뒤 …. 상한에 가깝다: …"
                        line = "[Worklog 크기] " + line[len(omit(omitted).rstrip("\n")) + len(" ("):-len(")")]
                    break
    return body, level, line


def turn_size_note(d, who, tool):
    """Inside locked(d), 2.39.0 (HOOK_TOOLS resume_inject False: agy): the size line the session's SessionStart injection would
    carry now (injection(peek=True) + injection_head + fit_injection: the same text and numbers, nothing written, no update
    check), or None — no current work (not PROVIDED), below 90%, no limit, or the over note."""
    status, build, _ = injection(d, who, peek=True)
    if status != "PROVIDED":
        return None
    text, omitted = build(0)
    return fit_injection(tool, injection_head(d, who, tool, status), build, text, omitted)[2]


def agy_hold_of(s):
    """The agy hold stage (AGY_HOLDS) of a session; None = no block to hold. A session file without agy_hold (written by an
    earlier core, 2.24.0–2.38.0, or rewritten by one) gets the stage this core would have reached, from the values those cores
    keep: blocked_turn == turn → "blocked" (no PreInvocation since the block); one turn later with in_turn → "rerun" (the re-run
    started), without → "blocked" (a Stop passed with no PreInvocation between); two turns later, outside a turn → "passed" (the
    re-run's Stop passed), inside a turn → "rerun" (late copies advanced the counter before the re-run started; the regular
    order without delays never gets here, an extra Stop or a mid-conversation SessionStart can, and then one check may be lost
    against reading it as over: docs/FORMAT.md 'Hook 중복'). Three or more turns later the next user message has started: the block is over (None)."""
    if "agy_hold" in s:
        return s["agy_hold"]
    b, t = s["blocked_turn"], s["turn"]
    if not b:
        return None
    if t == b:
        return "blocked"
    if t - b == 1:
        return "rerun" if s["in_turn"] else "blocked"
    if t - b == 2:
        return "rerun" if s["in_turn"] else "passed"
    return None


def agy_seen(s, key, event, hold):
    """Session changes for a new (not duplicate) agy PreInvocation: remember its key, forget the last Stop number and move the
    hold of a block on (hold = agy_hold_of(s), written once known): "blocked" → "rerun"; "passed" → "clear" when this
    PreInvocation starts a user message (invocationNum 0; missing or not a number counts as 0)."""
    inv, steps = event.get("invocationNum"), event.get("initialNumSteps")
    first = not (type(inv) is int and inv != 0)
    known = type(inv) is int and type(steps) is int  # only a numbered key can tell a late copy from a new call
    hold = "rerun" if hold == "blocked" else "clear" if first and hold == "passed" else hold
    return {"agy_pre": key, "agy_stop": None,
            **({"agy_recent": ((s.get("agy_recent") or []) + [key])[-AGY_RECENT:]} if known else {}),
            **({"agy_hold": hold} if hold else {})}


def cmd_turn_start(args):
    """UserPromptSubmit hook: turn += 1. No output (agy: `{}`). Does nothing while off.
    2.39.0: for a tool whose resumed conversation gets no SessionStart (HOOK_TOOLS resume_inject False: agy), the call that
    starts a turn also gives the SessionStart size line (turn_size_note) as a system message, once per conversation and
    current work (session size_noted), when the session has a current work and its injection would carry that line now.
    agy's PreInvocation fires before every model call (invocationNum 0, 1, 2 … across the tool calls of a turn; 2.24.1 read it
    as restarting at each tool call, which was wrong — the repeats came from a doubled hook, 2.24.2). For agy the first
    PreInvocation after a Stop (or SessionStart) starts the turn and the rest of that turn is ignored: session in_turn.
    2.39.0 fix: every new agy PreInvocation (a key other than agy_pre; while a block holds, also not among agy_recent) forgets
    the last Stop (agy_stop = None) and moves the block's hold on (agy_seen, AGY_HOLDS). agy sent executionNum 0 for the Stop of
    every user message (measured 2026-11-24, -p and the interactive screen), so a remembered 0 had made every later turn's
    Stop look like the duplicate of the first. Measured 2026-11-24 with the hook in both the project and the user hooks.json:
    the registrations ran one after the other, never interleaved. The order model the hold is enumerated against
    (tests/agy_order_model.py) is in docs/FORMAT.md 'Hook 중복'."""
    d, who, event = hook_input(args)
    tool = hook_tool(args.tool)
    agy = tool["marks"] == "agy"  # agy marks: agy_pre + in_turn; hook_keys: the prompt's own id
    note = None
    if d and who and not is_off(d):
        with locked(d):
            s = session_or_new(d, *who)
            key = f"{event.get('invocationNum')}/{event.get('initialNumSteps')}" if agy else None
            # claude·codex (2.25.0): the prompt's own id (Codex sends turn_id; prompt_id if a tool sends one). No id → counted as before
            pid = None if agy else next((v for v in (event.get("prompt_id"), event.get("turn_id")) if isinstance(v, str) and v), None)
            recent = s.get("agy_recent") or []
            hold = agy_hold_of(s) if agy else None
            if agy and (key == s.get("agy_pre") or hold in AGY_HOLDS[:3] and key in recent):
                pass  # the same PreInvocation delivered again by a second hook registration (2.24.2); while a block holds, also
                # one that comes after a Stop (2.39.0: agy_recent). Not otherwise, so a host that reuses a key still counts turns
            elif pid and s["hook_keys"].get("UserPromptSubmit") == pid:  # the same prompt delivered again by a second registration
                pass
            elif not (agy and s.get("in_turn")):
                cur, noted = s["current_work"], s.get("size_noted") or []
                if not tool["resume_inject"] and cur and cur not in noted:  # 2.39.0: once per conversation and work
                    try:
                        note = turn_size_note(d, who, args.tool)
                    except (Reject, OSError, ValueError):  # unreadable ledger or index (as cmd_hook's UNAVAILABLE): no line this
                        note = None                         # turn, tried again next turn
                    except Exception as e:  # a core fault: still never fail the hook or skip the turn count; leave a one-line
                        note = None         # trace on stderr (stdout stays the one JSON object)
                        print(f"Worklog turn-start: 크기 안내를 건너뜀({type(e).__name__}: {norm(str(e))})", file=sys.stderr)
                update_session(d, *who, turn=s["turn"] + 1, in_turn=True, hooks_seen=dict(s["hooks_seen"], UserPromptSubmit=now()),
                               **(agy_seen(s, key, event, hold) if agy else {}),
                               **({"hook_keys": dict(s["hook_keys"], UserPromptSubmit=pid)} if pid else {}),
                               **({"size_noted": noted + [cur]} if note else {}))  # the mark is written before the line is printed
            elif agy:
                update_session(d, *who, **agy_seen(s, key, event, hold))
    if note:
        print(hook_output(args.tool, note + "\n"))
    elif tool["empty_reply"] is not None:
        print(tool["empty_reply"])


def cmd_stop_hook(args):
    """Stop hook: block once if this turn has no save, skip or work selection. Does nothing while off.
    When the turn ends (satisfied, or already blocked once: stop_hook_active) the turn counter advances here too, so a next
    turn that starts without UserPromptSubmit (`!` shell input, another session's notification) still needs its own save or skip.
    agy (2.39.0): a block starts a hold (AGY_HOLDS) during which no Stop is blocked; within the order model of docs/FORMAT.md
    'Hook 중복' one user message is blocked at most once (enumerated by tests/agy_order_model.py)."""
    d, who, event = hook_input(args)
    tool = hook_tool(args.tool)
    agy = tool["marks"] == "agy"  # agy marks: agy_stop/agy_pre + blocked_turn covers the re-entry turn; hook_keys: Stop key

    def answer(block, reason=None):  # Claude/Codex/pi: block → {"decision": "block"}, else nothing; agy: {"decision": "continue"} or {}
        if block:
            print(json.dumps({"decision": tool["stop_decision"], "reason": reason}, ensure_ascii=False))
        elif tool["empty_reply"] is not None:
            print(tool["empty_reply"])

    if not (d and who) or is_off(d) or event.get("terminationReason") in tool["cancel_reasons"]:
        answer(False)
        return
    try:
        with locked(d):
            s = load_session(d, *who) or new_session()
            if agy and event.get("executionNum") is not None and s.get("agy_stop") == event.get("executionNum"):
                answer(False)  # the same Stop delivered again by a second hook registration (2.24.2): already judged. agy_stop
                # lasts until the next new PreInvocation (2.39.0 fix), so the next turn's Stop with the same number is judged
                return
            if agy:
                s["agy_stop"] = event.get("executionNum")
            active = event.get("stop_hook_active") is True
            last_turn, _, last = s["hook_keys"].get("Stop", "").partition("@")
            try:  # claude·codex (2.25.0): started before the session's previous Stop had finished, at the turn that Stop left, with
                # the same stop_hook_active: the same Stop run by a second registration (they run in parallel). Already judged
                if not agy and last_turn == f"{s['turn']}/{int(active)}" and STARTED < float(last):
                    answer(False)
                    return
            except ValueError:
                pass
            # Blocked once already: stop_hook_active (Claude Code, Codex) or this core's own mark (2.24.0: agy and pi hooks carry no such
            # flag). agy re-enters the loop with a new PreInvocation, which starts turn+1 (2.24.1), so the mark covers that turn too.
            # 2.39.0 (agy): the hold (AGY_HOLDS) replaces the turn arithmetic, which delayed deliveries could inflate; a session
            # file of an earlier core gets its stage from agy_hold_of
            hold = agy_hold_of(s) if agy else None
            once = active or s["blocked_turn"] == s["turn"] or hold in AGY_HOLDS[:3]
            done = s["turn"] in (s["saved_turn"], s["skipped_turn"], s["selected_turn"]) or once
            after = s["turn"] + 1 if done else s["turn"]
            update_session(d, *who, in_turn=False, hooks_seen=dict(s["hooks_seen"], Stop=now()), **({"agy_stop": s["agy_stop"], "agy_pre": None} if agy else {}),
                           **({"agy_hold": "blocked"} if agy and not done else {"agy_hold": "passed"} if hold == "rerun" else
                              {"agy_hold": hold} if hold else {}),
                           **({"turn": after} if done else {"blocked_turn": s["turn"]}),
                           **({} if agy else {"hook_keys": dict(s["hook_keys"], Stop=f"{after}/{int(active)}@{time.time():.6f}")}))
    except SessionCorrupt as e:
        if event.get("stop_hook_active") is not True:  # 한 번 막힌 뒤에는 다시 막지 않는다(무한 반복 방지)
            answer(True, f"Worklog: 세션 파일을 읽을 수 없습니다({e}). save 또는 skip으로 다시 만든 뒤 마치세요.")
        else:
            answer(False)
        return
    if done:
        answer(False)
        return
    q = shlex.quote
    skip = f'python3 -B {q(str(Path(__file__).resolve()))} skip "이유" --tool {q(who[0])} --session {q(who[1])} --root {q(str(d.parent))}'
    answer(True, "Worklog: 이번 턴에 save가 없습니다. 기록할 것이 있으면 save, "
                 f"읽기 전용 턴이거나 작업이 지정되지 않았으면 `{skip}`를 실행한 뒤 마치세요.")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="wl.py", description="Worklog 공용 코어 (형식 2)")
    commands = {"works": cmd_works, "use": cmd_use, "new-work": cmd_new_work, "show": cmd_show, "save": cmd_save,
                "skip": cmd_skip, "close": cmd_close, "verify": cmd_verify, "archive": cmd_archive, "reopen": cmd_reopen, "find": cmd_find,
                "reassign": cmd_reassign, "rename": cmd_rename,
                "off": cmd_off, "on": cmd_on, "hook": cmd_hook, "turn-start": cmd_turn_start, "stop-hook": cmd_stop_hook,
                "version": cmd_version, "update": cmd_update}
    ap.add_argument("command", choices=[*commands, "help"])
    ap.add_argument("arg", nargs="?", help="skip의 이유 / use·archive·reopen·rename의 작업 id / reassign의 잘못된 작업 id / new-work의 제목 / update의 check·rollback / find의 검색어")
    ap.add_argument("arg2", nargs="?", help="reassign의 맞는 작업 id / rename의 새 제목")
    ap.add_argument("--mode", choices=UPDATE_MODES, help="update: 갱신 알림 방식 설정(notify·off)")
    ap.add_argument("--root")
    ap.add_argument("--tool")
    ap.add_argument("--session")
    ap.add_argument("--quote", help="use·new-work·reassign·rename: 사용자가 작업을 지정하거나 고치라고 한 원문 / off: 사용자가 끄라고 한 원문")
    ap.add_argument("--reason", help="off: 끄는 이유(선택)")
    ap.add_argument("--work", help="show·verify·close·reopen --closed: 대상 작업 id")
    ap.add_argument("--closed", nargs="?", const=True, help="show: 닫힌 묶음 목록, show --closed <label>: 그 묶음 전문, show --closed --all: "
                                                           "닫힌 결정 전부 / reopen --closed <label>: 닫힌 묶음 열기 (2.30.0)")
    ap.add_argument("--folded", nargs="?", const=True, help="show: 출력 기준을 넘어 show·use가 접은 부분만(산출물 절·"
                                                           "오래된 열린 결정), show --folded <쪽>: 그 쪽 (2.37.0)")
    ap.add_argument("--json", action="store_true", help="show: 사람용 텍스트 대신 JSON 한 덩이(format·core·work·title·state·unseen·project, 필드 잠정)")
    ap.add_argument("--all", action="store_true", help="verify: 모든 작업 + index 일관성 / show --closed --all: 닫힌 결정 전부")
    ap.add_argument("--events", help="reassign: 옮길 사건 범위(E0003-E0005 또는 E0003,E0007)")
    ap.add_argument("--force", action="store_true", help="new-work·reassign --new: 같은 턴의 두 번째 새 작업 거부를 풀어 하나 더 만든다")
    ap.add_argument("--new", help="reassign: 맞는 작업이 아직 없을 때 <맞는 id> 대신 새 작업 제목(새 작업을 만들며 옮긴다)")
    ap.add_argument("--ts", help="save(가져오기 전용): 사건이 실제로 일어난 UTC 시각 YYYY-MM-DDTHH:MM:SSZ. "
                                 "refs에 occurred_at으로 남고 상태는 이 시각 순서로 계산된다. --tool <도구> --session <원래 세션 id>와 함께 쓴다 "
                                 "(예: save --tool codex --session 01a1… --ts 2026-10-23T09:00:00Z)")
    args = ap.parse_intermixed_args(argv)  # 3.9 argparse도 `skip --tool claude "이유" --root …`처럼 섞인 순서를 받는다
    args.root_explicit = bool(args.root)  # hooks: an explicit --root wins over the event's cwd (2.25.0)
    args.root = args.root or str(candidate_root(os.getcwd()))  # 2.25.0: --root wins; otherwise the git top level / nearest records
    if args.command == "help":
        print(f"worklog core {VERSION} (format {FORMAT})\n" + SAVE_HELP)
        return
    try:
        if args.command in ("archive", "reopen") and not args.arg and not (args.command == "reopen" and args.closed is not None):
            raise Reject(f"{args.command} <id> 형식입니다.")
        commands[args.command](args)
    except (Reject, OSError, ValueError) as e:  # traceback 대신 구조화된 거부
        error = str(e) if isinstance(e, Reject) else f"{type(e).__name__}: {e}. 사용자에게 보고하세요."
        if args.command in ("hook", "turn-start", "stop-hook"):  # Hook은 도구를 멈추지 않는다
            print(f"Worklog {args.command}: {error}", file=sys.stderr)
            return
        print(json.dumps({"ok": False, "error": error}, ensure_ascii=False))
        sys.exit(2)


if __name__ == "__main__":
    main()
