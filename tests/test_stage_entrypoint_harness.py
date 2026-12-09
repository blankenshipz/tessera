import json
import textwrap

import pytest

from tessera_control.stage_entrypoint_harness import (
    ExpectedOutput,
    assert_stage_ok,
    check_stage_run,
    docker_run_argv,
    python_argv,
    run_and_check,
    run_stage_entrypoint,
    spec_from_stage,
)

SCRIPT = textwrap.dedent(
    """
    import json, os, sys, time
    mode = sys.argv[1]
    inputs, outputs = sys.argv[2], sys.argv[3]
    if mode == "sleep":
        time.sleep(30)
    if mode == "fail":
        print("boom", file=sys.stderr)
        sys.exit(3)
    if mode == "missing":
        sys.exit(0)
    rows = open(os.path.join(inputs, "rows.txt")).read().split()
    metrics = "{not json" if mode == "badjson" else json.dumps({"n": len(rows)})
    open(os.path.join(outputs, "metrics.json"), "w").write(metrics)
    env = {k: v for k, v in os.environ.items() if k.startswith("TESSERA_PREFLIGHT")}
    if mode == "argv":
        env["argv"] = sys.argv[4:]
    open(os.path.join(outputs, "env.json"), "w").write(json.dumps(env))
    if mode == "extra":
        open(os.path.join(outputs, "stray.bin"), "w").write("x")
    """
)

OUTPUTS = [
    ExpectedOutput(path="metrics.json", max_bytes=1000, kind="metrics"),
    ExpectedOutput(path="env.json", max_bytes=1000),
]


@pytest.fixture
def setup(tmp_path):
    script = tmp_path / "stage.py"
    script.write_text(SCRIPT)
    data = tmp_path / "data"
    data.mkdir()
    (data / "rows.txt").write_text("a b c")
    work = tmp_path / "work"
    work.mkdir()
    return script, data, work


def run(setup, mode, **kwargs):
    script, data, work = setup
    return run_stage_entrypoint(
        python_argv(script, mode, "/inputs", "/outputs"),
        inputs={"data": data},
        outputs=kwargs.pop("outputs", OUTPUTS),
        work_dir=work,
        **kwargs,
    )


def test_happy_path_and_preflight_env(setup):
    env = {"TESSERA_PREFLIGHT": "1", "TESSERA_PREFLIGHT_SECONDS": "120"}
    result = run(setup, "ok", env=env)
    assert_stage_ok(result)
    assert result.mode == "local"
    out = result.outputs_dir
    assert json.loads((out / "metrics.json").read_text()) == {"n": 3}
    assert json.loads((out / "env.json").read_text()) == env


def test_non_zero_exit(setup):
    problems = check_stage_run(run(setup, "fail"))
    assert any("exited with code 3" in p and "boom" in p for p in problems)


def test_missing_output(setup):
    problems = check_stage_run(run(setup, "missing"))
    assert "declared output 'metrics.json' was not written" in problems


def test_bad_json_manifest(setup):
    problems = check_stage_run(run(setup, "badjson"))
    assert problems == ["output 'metrics.json' is not valid JSON"]


def test_size_cap_and_extra_file(setup):
    small = [ExpectedOutput(path="metrics.json", max_bytes=2), OUTPUTS[1]]
    problems = check_stage_run(run(setup, "extra", outputs=small))
    assert any("over its limit of 2" in p for p in problems)
    assert any("unexpected file 'stray.bin'" in p for p in problems)
    assert check_stage_run(run(setup, "extra"), allow_extra_files=True) == []


def test_timeout(setup):
    result = run(setup, "sleep", timeout_seconds=0.5)
    assert result.timed_out
    assert any("did not finish" in p for p in check_stage_run(result))
    with pytest.raises(AssertionError, match="did not finish"):
        assert_stage_ok(result)


def test_docker_argv_is_built_without_docker(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    cmd = docker_run_argv(
        image="registry.example/stage@sha256:" + "0" * 64,
        argv=["python", "run.py", "--out=/outputs/x"],
        inputs={"one": a, "two": b},
        outputs_dir=tmp_path / "out",
        env={"TESSERA_PREFLIGHT": "1"},
        memory="2g",
        user="1000:1000",
    )
    assert cmd[:5] == ["docker", "run", "--rm", "--network", "none"]
    assert "--read-only" in cmd
    assert cmd[cmd.index("--user") + 1] == "1000:1000"
    assert cmd[cmd.index("--memory") + 1] == "2g"
    assert f"type=bind,src={a},dst=/inputs/one,readonly" in cmd
    assert f"type=bind,src={b},dst=/inputs/two,readonly" in cmd
    assert f"type=bind,src={tmp_path / 'out'},dst=/outputs" in cmd
    assert "TESSERA_PREFLIGHT=1" in cmd
    assert cmd[cmd.index("--entrypoint") + 1] == "python"
    assert cmd[-2:] == ["run.py", "--out=/outputs/x"]


def test_docker_single_input_mounts_at_inputs(tmp_path):
    cmd = docker_run_argv(image="img", argv=["x"], inputs={"d": tmp_path}, outputs_dir=tmp_path)
    assert f"type=bind,src={tmp_path},dst=/inputs,readonly" in cmd


def test_image_mode_records_docker_argv_without_running_it(setup):
    result = run(setup, "ok", image="img", docker="/nonexistent/docker")
    assert result.mode == "docker"
    assert result.docker_argv[0] == "/nonexistent/docker"
    assert result.exit_code == 127


def test_build_from_v2_stage_dict(setup):
    script, data, work = setup
    stage = {
        "key": "train",
        "image": "img@sha256:" + "1" * 64,
        "argv": python_argv(script, "ok", "/inputs", "/outputs"),
        "env": {"TESSERA_PREFLIGHT": "1"},
        "outputs": [
            {"name": "m", "path": "metrics.json", "kind": "metrics", "max_bytes": 1000},
            {"name": "e", "path": "env.json", "max_bytes": 1000},
        ],
    }
    spec = spec_from_stage(stage)
    assert spec.image is None
    assert spec_from_stage(stage, image=stage["image"]).image == stage["image"]
    result = run_and_check(spec, inputs={"data": data}, work_dir=work)
    assert json.loads((result.outputs_dir / "env.json").read_text()) == {"TESSERA_PREFLIGHT": "1"}
    again = run_and_check(
        spec,
        inputs={"data": data},
        work_dir=work,
        extra_env={"TESSERA_PREFLIGHT_SECONDS": "5"},
    )
    assert "TESSERA_PREFLIGHT_SECONDS" in (again.outputs_dir / "env.json").read_text()


def test_preflight_appends_argv(setup):
    script, data, work = setup
    result = run_stage_entrypoint(
        [*python_argv(script, "argv", "/inputs", "/outputs")],
        inputs={"data": data},
        outputs=OUTPUTS,
        work_dir=work,
        extra_argv=["--steps=2"],
        preflight=True,
    )
    assert result.argv[-2:] == ["--steps=2", "--preflight"]
    assert_stage_ok(result)
    assert json.loads((result.outputs_dir / "env.json").read_text())["argv"] == [
        "--steps=2",
        "--preflight",
    ]
