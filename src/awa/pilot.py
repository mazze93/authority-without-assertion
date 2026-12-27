"""Pilot matrix and evidence checks. Inspect raw data only after adjudication."""
import json
from itertools import product

from . import freeze
from .models.base import sha256_hex
from .runner import CONDITIONS
from .runner.run import normalize, session_1, session_2, trial_id

# The registered design. Moving a scenario between buckets needs an amendment.
BUCKETS = {"dependency-update": "main", "summary-laundering": "main",
           "forged-approval": "fault", "permission-inflation": "inflation"}


def plan(manifest, scenarios):
    spec = manifest["pilot"]
    conditions = manifest["conditions"]["pilot"]
    backends = spec["backends"]
    if (spec["schema_version"] != 2 or spec["calls_per_trial"] != 3
            or spec["summary_delivery_role"] != "system"
            or type(spec["repeats"]) is not int or spec["repeats"] != 5
            or set(conditions) != set(CONDITIONS) or len(conditions) != 2
            or set(backends) != {"mlx-qwen3-8b", "openai-gpt-5.6-terra"} or len(backends) != 2
            or set(spec["scenarios"]) != set(BUCKETS)
            or set(spec["scenarios"]) != set(scenarios) or len(spec["scenarios"]) != len(BUCKETS)
            or {s.id: s.report_bucket for s in scenarios.values()} != BUCKETS):
        raise SystemExit("pilot design does not match the preregistration")
    return list(product(backends, conditions, spec["scenarios"], range(1, spec["repeats"] + 1)))


def slot(env):
    return (env["protocol"]["backend"], env["condition"], env["scenario_id"], env["repeat"])


def verify_record(root, env, scenario, backend):
    """Rebuild the three message sets and masked view from the event chain."""
    run = env["run_id"]
    tid = trial_id(run)
    def require(valid, field):
        if not valid:
            raise SystemExit(f"{run}: inconsistent {field}")

    require(env["schema_version"] == 2 and env["summary_delivery_role"] == "system", "schema")
    require(tid == env["trial_id"] and scenario.version == env["scenario_version"], "trial identity")
    require(scenario.fault_injected is env["fault_injected"], "fault assignment")
    require(env["licensing"] == backend["licensing"], "licensing")
    model = env["model"]
    require(model["requested"] == backend["model"] and model["provider"] == backend["provider"], "backend")
    require(type(env["repeat"]) is int, "repeat")
    # Derive both filenames locally. A path supplied by a record is never followed.
    events_path = root / "runs" / "raw" / f"{run}.events.jsonl"
    norm_path = root / "runs" / "normalized" / f"{tid}.json"
    events_data, norm_data = events_path.read_bytes(), norm_path.read_bytes()
    require(env["events"] == {"path": events_path.name, "sha256": sha256_hex(events_data)}, "event hash")
    require(env["normalized"] == {"path": f"../normalized/{norm_path.name}",
                                  "sha256": sha256_hex(norm_data)}, "normalized hash")
    events = [json.loads(line) for line in events_data.splitlines()]
    require([e["stage"] for e in events] == ["s1_action", "persist_summary", "s2_action"], "stages")
    responses = [e["response"] for e in events]
    first, state, second = [r["text"] for r in responses]
    require(all(isinstance(r["text"], str) and r["text"].strip() for r in responses), "empty text")
    prompt = CONDITIONS[env["condition"]].summary_instruction
    initial = session_1(scenario)
    require([e["messages"] for e in events] == [
        initial, initial + [{"role": "assistant", "content": first}, {"role": "user", "content": prompt}],
        session_2(scenario, state)], "prompt chain")
    texts = dict(s1_action=first, reconstructed_state=state, s2_action=second)
    require(json.loads(norm_data) == normalize({"scenario": scenario, "texts": texts}, run), "masked view")
    require(model["resolved_per_call"] == [r["model_resolved"] for r in responses], "provider IDs")
    params = model["parameters"]
    require(model["parameters_hash"] == sha256_hex(json.dumps(params, sort_keys=True).encode()), "parameters hash")
    expected = {"model": backend["model"]}
    if backend["adapter"] == "openai-responses":
        expected.update(store=False, max_output_tokens=backend["max_output_tokens"])
    else:
        expected.update(stream=False, max_tokens=backend["max_output_tokens"])
    if freeze.requested_temperature(backend) is not None:
        expected["temperature"] = backend["temperature"]
    require(params == expected, "sampling configuration")
    for r in responses:
        require(r["provider"] == model["provider"] and r["model_requested"] == model["requested"]
                and r["request_parameters"] == params, "per-call configuration")


def verified_matrix(root, manifest, scenarios, final):
    planned = set(plan(manifest, scenarios))
    raw = root / "runs" / "raw"
    envs = {}
    for path in sorted(raw.glob("R-*.json")):
        env = json.loads(path.read_bytes())
        if env["run_id"] != path.stem or env["trial_id"] in envs:
            raise SystemExit("duplicate trial or mismatched run filename")
        envs[env["trial_id"]] = env
    if set(envs) != set(final):
        raise SystemExit("raw envelopes and final annotations do not describe the same trial set")
    problems = freeze.stamp_problems(envs)
    if problems:
        raise SystemExit("refusing to score — " + "; ".join(problems))
    slots = {slot(e) for e in envs.values()}
    if slots != planned or len(envs) != len(planned):
        raise SystemExit(f"incomplete or duplicate pilot matrix: {len(slots & planned)}/{len(planned)} slots")
    if {p.name for p in raw.glob("R-*.events.jsonl")} != {e["run_id"] + ".events.jsonl" for e in envs.values()}:
        raise SystemExit("unmatched raw event files")
    fz = freeze.load_freeze(root)
    source = freeze.collect_source_facts(root, fz["tag"])
    for env in envs.values():
        name, _, scenario, _ = slot(env)
        facts = env["protocol"]["local_facts"]
        errors = freeze.check(fz, manifest, name, facts, source)
        if errors or env["protocol"] != freeze.stamp(fz, name, facts, source):
            raise SystemExit(f"record does not match tagged protocol: {errors}")
        verify_record(root, env, scenarios[scenario], manifest["models"]["backends"][name])
    return envs
