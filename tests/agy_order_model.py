"""Enumerates agy hook delivery orders against the real core (2.39.0) and checks that one user message is blocked at most once.

Model (docs/FORMAT.md 'Hook 중복', agy): per user message the host emits the logical events P0, [P1..Pk for k tool calls],
S0 and, when an answer it waits for blocks, a re-run P and S1, … (at most R re-runs). Registration A gets every event at once,
in order. With two registrations, B gets each event (blocked Stops included) ① right after A, ② after the next logical
event, ③ after the next two (across user messages too) or ④ never. The host waits for A and for B's ① answer only: a late B
answer (②③) is counted but does not make the host re-run. Number variants: the re-run's Stop numbered 0, the re-run's
PreInvocation numbered 0, k = 0..2. The model's behaviour per message: N never saves, A saves (skip) after its first block
(after the re-run's PreInvocation, before its Stop, as a model does; --save-before-rerun: before that PreInvocation), B saves
before its Stop. The host re-runs after a block or never does. initialNumSteps rises through the conversation (measured).

Properties: (가) at most one block answer per user message; (나) no delay, host re-runs, measured numbering: exactly one block
for an N or A message and none for B; (다) lost checks of messages without save, counted two ways: no block answer at all,
and no block among the answers the host waited for (A and B ①); (라) block answers before the message's own first Stop
(blocked before the work).

--switch: also runs that start on an earlier core (9d43676, 07c1b45 from git; skipped with a note when the history is
missing): the first n logical events go to the earlier core, the rest to this core; n = 0 … the length of this core's first
two user messages without delays (on an earlier core that can reach one or two events into the third message).
--switch-delays D: delays for those runs anywhere in the run (every base). --switch-measured-delays M (> D): also runs with
D+1 … M delays, for the bases with measured numbering and two registrations only, placed within that same two-message length
(--switch-measured-third N|A|B: and only the save patterns whose third message does that).
--compare CORE: runs every configuration also on CORE in place of this core and counts the configurations where this core
loses more (or fewer) checks than CORE, with the smallest such example. Property there: no user message reaches two blocks with a block answered by this core (messages the earlier core alone
blocked twice are counted apart). The earlier cores' own defect (from the second message no Stop is judged) is no violation.

Counts: "configurations" are the inputs (a delay may sit on an index the run never reaches); "distinct runs" counts the
configurations whose reached delay choices differ.

Run: python3 -B tests/agy_order_model.py [--delays 2] [--reruns 6] [--switch] [--jobs 8]. Exit 1 if (가) or (나) fails."""
import argparse
import contextlib
import importlib.util
import io
import itertools
import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
from pathlib import Path

CORE = Path(__file__).resolve().parent.parent / "core" / "wl.py"
CMP = None
OLD_TAGS = ("9d43676", "07c1b45")
CORES = {}
ROOT = None
SAVE_BEFORE_RERUN = False


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def old_sources():
    out = {}
    for tag in OLD_TAGS:
        p = subprocess.run(["git", "-C", str(CORE.parents[1]), "show", f"{tag}:core/wl.py"], capture_output=True)
        if p.returncode == 0 and p.stdout:
            dest = Path(tempfile.mkdtemp()) / "core"
            dest.mkdir()
            (dest / "wl.py").write_bytes(p.stdout)
            out[tag] = dest / "wl.py"
    return out


def setup(olds=None, save_before=False, cmp=None):
    global ROOT, SAVE_BEFORE_RERUN, CMP
    SAVE_BEFORE_RERUN, CMP = save_before, cmp
    home = Path(tempfile.mkdtemp())
    (home / "config.json").write_text(json.dumps({"update": "off"}))
    os.environ["WL_HOME"] = str(home)
    CORES["new"] = load("wl_model_new", CORE)
    if cmp:
        CORES["cmp"] = load("wl_model_cmp", cmp)
    for tag, path in (olds or {}).items():
        CORES[tag] = load(f"wl_model_{tag}", path)
    ROOT = Path(tempfile.mkdtemp()).resolve()
    call("new", ["new-work", "t", "--quote", "새 작업", "--tool", "agy", "--session", "s0"])


def call(core, argv, event=None):
    sys.stdin = io.StringIO(json.dumps(event or {}))
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        try:
            CORES[core].main([*argv, "--root", str(ROOT)])
        except SystemExit:
            pass
    return out.getvalue()


def hook(core, cmd, event):
    out = call(core, [cmd, "--tool", "agy"], dict(event, conversationId="c1", workspacePaths=[str(ROOT)]))
    return '"continue"' in out


def run(params, this="new"):
    """→ per message: all block answers, waited block answers, block answers by this core; before-work blocks; events; the
    delay choices reached."""
    regs, rerun_s0, rerun_p0, k, saves, reruns, R, old, switch_at, delays = params
    for p in (ROOT / ".worklog" / "sessions").glob("agy_c1.json"):
        p.unlink()
    n = len(saves)
    blocks, waited_blocks, new_blocks = [0] * n, [0] * n, [0] * n
    state = {"idx": 0, "pending": [], "m": 0, "own_stop": False, "early": 0, "reached": []}
    core = lambda: this if old is None or state["idx"] >= switch_at else old

    def count(b, c, waited):
        if b:
            blocks[state["m"]] += 1
            waited_blocks[state["m"]] += waited
            new_blocks[state["m"]] += c == this
            if not state["own_stop"]:
                state["early"] += 1
        return b

    def deliver(cmd, ev, waited):
        c = core()
        return count(hook(c, cmd, ev), c, waited)

    def skip():
        call(core(), ["skip", "모형", "--tool", "agy", "--session", "c1"])

    def emit(cmd, ev):  # one logical event: A, B ① (answers the host waits for), then the late B copies that fall due
        i = state["idx"]
        if cmd == "stop-hook":
            state["own_stop"] = True
        waited = deliver(cmd, ev, True)
        choice = delays.get(i, 0) if regs == 2 else 3
        if regs == 2 and i in delays:
            state["reached"].append((i, choice))
        if choice == 0:
            waited = deliver(cmd, ev, True) or waited
        for item in state["pending"]:
            item[0] -= 1
        due = [x for x in state["pending"] if x[0] == 0]
        state["pending"] = [x for x in state["pending"] if x[0] > 0]
        for _, c, e in due:
            deliver(c, e, False)
        if choice in (1, 2):
            state["pending"].append([choice, cmd, ev])
        state["idx"] += 1
        return waited

    hook(core(), "hook", {})
    if regs == 2:
        hook(core(), "hook", {})
    steps = 1
    for m, save in enumerate(saves):
        state["m"], state["own_stop"] = m, False
        inv = 0
        emit("turn-start", {"invocationNum": 0, "initialNumSteps": steps})
        steps += 2
        for inv in range(1, k + 1):
            emit("turn-start", {"invocationNum": inv, "initialNumSteps": steps})
            steps += 2
        if save == "B":
            skip()
        num, saved = 0, save == "B"
        blocked = emit("stop-hook", {"executionNum": num, "terminationReason": "NO_TOOL_CALL", "continuationActive": False})
        r = 0
        while blocked and reruns and r < R:
            r += 1
            if save == "A" and not saved and SAVE_BEFORE_RERUN:
                skip()
                saved = True
            inv = 0 if rerun_p0 else inv + 1
            emit("turn-start", {"invocationNum": inv, "initialNumSteps": steps})
            steps += 2
            if save == "A" and not saved:
                skip()
                saved = True
            num = 0 if rerun_s0 else num + 1
            blocked = emit("stop-hook", {"executionNum": num, "terminationReason": "NO_TOOL_CALL", "continuationActive": False})
    for _, c, e in state["pending"]:
        deliver(c, e, False)
    return blocks, waited_blocks, new_blocks, state["early"], state["idx"], tuple(state["reached"])


def init_worker(olds, save_before, cmp):
    setup(olds, save_before, cmp)


def check(params):
    blocks, waited, new, early, length, reached = run(params)
    regs, rerun_s0, rerun_p0, k, saves, reruns, R, old, switch_at, delays = params
    nosave = [m for m, s in enumerate(saves) if s != "B"]
    lost_all = sum(1 for m in nosave if blocks[m] == 0)
    lost_waited = sum(1 for m in nosave if waited[m] == 0)
    if old is None:
        bad_ga = max(blocks) > 1
        old_twice = False
    else:
        bad_ga = any(b > 1 and nb > 0 for b, nb in zip(blocks, new))
        old_twice = any(b - nb > 1 for b, nb in zip(blocks, new))
    plain = old is None and not delays and reruns and not rerun_s0 and not rerun_p0
    bad_na = plain and blocks != [0 if s == "B" else 1 for s in saves]
    sig = (params[:9], reached)
    diff = None
    if CMP:
        cb, cw = run(params, "cmp")[:2]
        diff = (lost_all - sum(1 for m in nosave if cb[m] == 0), lost_waited - sum(1 for m in nosave if cw[m] == 0))
    return params, blocks, lost_all, lost_waited, early, bad_ga, bad_na, old_twice, sig, diff


def base_params(R):
    for regs, rerun_s0, rerun_p0, k, saves, reruns in itertools.product(
            (1, 2), (False, True), (False, True), (0, 1, 2), itertools.product("NAB", repeat=3), (True, False)):
        yield regs, rerun_s0, rerun_p0, k, "".join(saves), reruns, R


def delay_sets(n, D):
    yield {}
    for size in range(1, D + 1):
        for idxs in itertools.combinations(range(n), size):
            for choices in itertools.product((1, 2, 3), repeat=size):
                yield dict(zip(idxs, choices))


def all_params(R, D, lengths, switch, olds, D_switch, M_switch=0, M_third=None):
    for base in base_params(R):
        n, two = lengths[base]
        for delays in (delay_sets(n, D) if base[0] == 2 else ({},)):
            yield (*base, None, None, delays)
        if switch:
            measured = base[0] == 2 and not base[1] and not base[2] and (M_third is None or base[4][2] == M_third)
            for tag in olds:
                for at in range(0, two + 1):
                    for delays in (delay_sets(n, D_switch) if base[0] == 2 else ({},)):
                        yield (*base, tag, at, delays)
                    if measured:
                        for size in range(D_switch + 1, M_switch + 1):
                            for idxs in itertools.combinations(range(two), size):
                                for choices in itertools.product((1, 2, 3), repeat=size):
                                    yield (*base, tag, at, dict(zip(idxs, choices)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--delays", type=int, default=2)
    ap.add_argument("--reruns", type=int, default=6)
    ap.add_argument("--switch", action="store_true", help="also runs that start on 9d43676 / 07c1b45")
    ap.add_argument("--switch-delays", type=int, default=1)
    ap.add_argument("--switch-measured-delays", type=int, default=0)
    ap.add_argument("--switch-measured-third", choices=("N", "A", "B"), help="with --switch-measured-delays: only the save patterns whose third message is this (N, A or B)")
    ap.add_argument("--only-switch", action="store_true")
    ap.add_argument("--compare", help="another core to run every configuration on (lost checks compared)")
    ap.add_argument("--count", action="store_true", help="print the number of configurations and stop")
    ap.add_argument("--save-before-rerun", action="store_true")
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    a = ap.parse_args()
    olds = old_sources() if a.switch else {}
    if a.switch:
        missing = [t for t in OLD_TAGS if t not in olds]
        if missing:
            print("이력 없음, 건너뜀:", ", ".join(missing))
    setup(olds, a.save_before_rerun)  # the lengths come from this core
    lengths = {}
    for b in base_params(a.reruns):  # events of the whole run, and up to the end of the second message
        two = (*b[:4], b[4][:2], *b[5:])
        lengths[b] = (run((*b, None, None, {}))[4], run((*two, None, None, {}))[4])
    params = [p for p in all_params(a.reruns, a.delays, lengths, a.switch, olds, a.switch_delays, a.switch_measured_delays,
                                    a.switch_measured_third)
              if not (a.only_switch and p[7] is None)]
    if a.count:
        print(len(params))
        return
    total = {"configurations": len(params), "distinct runs": 0, "가 위반": 0, "나 위반": 0, "옛 코어만으로 두 번": 0}
    for kind in ("지연 없음", "지연 있음", "옛 코어에서 시작"):
        total.update({f"다 막힘 없음 최악({kind})": 0, f"다 막힘 없음 run({kind})": 0, f"다 기다린 막힘 없음 최악({kind})": 0,
                      f"다 기다린 막힘 없음 run({kind})": 0, f"라 최악({kind})": 0, f"라 run({kind})": 0, f"configurations({kind})": 0})
    if a.compare:
        total.update({"비교: 막힘 응답 없음이 더 많음": 0, "비교: 막힘 응답 없음이 더 적음": 0,
                      "비교: 기다린 막힘 없음이 더 많음": 0, "비교: 기다린 막힘 없음이 더 적음": 0})
    sigs, examples, worse = set(), [], []
    with multiprocessing.Pool(a.jobs, initializer=init_worker, initargs=(olds, a.save_before_rerun, a.compare)) as pool:
        for p, blocks, lost_all, lost_waited, early, bad_ga, bad_na, old_twice, sig, diff in pool.imap_unordered(check, params, chunksize=64):
            if diff:
                for name, v in (("막힘 응답 없음", diff[0]), ("기다린 막힘 없음", diff[1])):
                    if v:
                        total[f"비교: {name}이 더 {'많음' if v > 0 else '적음'}"] += 1
                if diff[0] > 0 or diff[1] > 0:
                    worse.append((len(p[-1]), p[8] or 0, str(p), blocks))
            sigs.add(sig)
            kind = "옛 코어에서 시작" if p[7] else "지연 있음" if p[-1] else "지연 없음"
            total[f"configurations({kind})"] += 1
            total["가 위반"] += bad_ga
            total["나 위반"] += bad_na
            total["옛 코어만으로 두 번"] += old_twice
            for name, v in (("다 막힘 없음", lost_all), ("다 기다린 막힘 없음", lost_waited), ("라", early)):
                total[f"{name} 최악({kind})"] = max(total[f"{name} 최악({kind})"], v)
                total[f"{name} run({kind})"] += v > 0
            if (bad_ga or bad_na) and len(examples) < 10:
                examples.append((p, blocks))
    total["distinct runs"] = len(sigs)
    print(json.dumps(total, ensure_ascii=False, indent=1))
    for e in examples:
        print("위반", e)
    for e in sorted(worse)[:3]:
        print("더 많이 빠짐(최소 예)", e[2], e[3])
    sys.exit(1 if total["가 위반"] or total["나 위반"] else 0)


if __name__ == "__main__":
    main()
