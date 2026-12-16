"""P5 分步驗收全程使用假工作站、模擬券商及臨時帳本。"""
import argparse
import json

import pytest

from test_edge_drill import DEMO, SimOps, acc_mod as p5, world  # noqa: F401


def run_case(world, cls=p5.Acceptance, **options):
    world.base_v1()
    lines = []
    acc = cls(SimOps(world), world.desk, out=lines.append, expect_login=DEMO, tag="U1", **options)
    rc = acc.run()
    log = "\n".join(lines)
    assert json.loads(lines[-2].removeprefix("分步結果 ")) == {
        str(i): v for i, v in acc.step_results.items()
    }, log
    assert acc.step_results[5] == "通過", log
    state = world.pm.state
    assert state["active_version"] == 3 and all(state["retiring"][p]["done"] for p in p5.PIPES), log
    assert not [o for o in world.broker.orders.values() if o["magic"] in p5.MAGICS.values()]
    return rc, acc.step_results, log


def test_quiet_market_requires_rerun_but_restart_and_retirement_still_verified(world, monkeypatch):
    class Quiet(p5.Acceptance):
        def _tranches(self):
            world.drift_every = 0
            return super()._tranches()

    monkeypatch.setattr(p5, "X0_TIMEOUT", 45)
    monkeypatch.setattr(p5, "X0_MOVE_AFTER", 10)
    rc, status, log = run_case(world, Quiet)
    assert rc == 3 and "驗收未完整" in log and "x0 止盈改到" in log, log
    assert status == {0: "通過", 1: "通過", 2: "通過", 3: "未觸及", 4: "通過", 5: "通過"}
    assert world.pid == 4001


@pytest.mark.parametrize("steps", ["2", "3", "4", "3,4"])
def test_only_requested_checks_plus_prerequisites(world, steps):
    selected = p5.selected_steps(steps)
    rc, status, log = run_case(world, steps=selected)
    assert rc == 0 and "補驗所選步驟通過" in log, log
    assert all(status[i] == ("通過" if i in selected | {0, 1, 5} else "未選") for i in range(6))
    assert world.pid == 4000 + (4 in selected)
    assert ("x0 在自己的止盈平倉" in log) == (3 in selected)
    assert ("掛單成交重錨" in log) == (2 in selected)


def test_skip_restart_cannot_pass_step_four(world):
    rc, status, log = run_case(world, steps={4}, restart=False)
    assert rc == 3 and status[4] == "只驗重發" and world.pid == 4000, log


@pytest.mark.parametrize("phase", ["reanchor", "before_restart"])
@pytest.mark.parametrize("restart", [True, False])
def test_step_four_cannot_reuse_demo_state_after_an_account_change(world, phase, restart):
    class Changed(p5.Acceptance):
        switch = False

        def wait(self, desc, *args, **kwargs):
            if desc.startswith("r 止損") and phase == "reanchor":
                self.switch = True
            return super().wait(desc, *args, **kwargs)

        def _restart_check(self, *args):
            if phase == "before_restart":
                self.switch = True
            return super()._restart_check(*args)

        def _observe(self, replay=False):
            if self.switch:
                self.switch = False
                original = self.ops.status
                def changed(**kwargs):
                    st = original(**kwargs)
                    st["gateway"]["account"]["login"] = DEMO + 1
                    return st
                self.ops.status = changed
                try:
                    return super()._observe(replay)
                finally:
                    self.ops.status = original
            return super()._observe(replay)

    rc, status, log = run_case(world, Changed, steps={4}, restart=restart)
    assert rc == 1 and status[4] == "失敗" and "演練帳戶已切換" in log, log
    assert world.pid == 4000 and "重發同一份目標：" not in log


@pytest.mark.parametrize("damage", ["missing", "stale", "touched"])
def test_unverified_order_evidence_is_failure_and_still_retires(world, monkeypatch, damage):
    class Missing(p5.Acceptance):
        def wait_with_move(self, desc, *args, **kwargs):
            world.drift_every = 0
            try:
                if damage == "touched":
                    # Observed a touch but there was no fill confirmation.
                    actual = self.quote
                    self.quote = lambda: (9., 9.)
                    try:
                        args[0]()
                    finally:
                        self.quote = actual
                return super().wait_with_move(desc, *args, **kwargs)
            except p5.WaitExpired:
                if damage == "missing":
                    self.st = {}
                if damage == "stale":
                    self.gw()["ea"]["last_book_at"] = "2015-01-01T00:00:00Z"
                raise

    monkeypatch.setattr(p5, "X0_TIMEOUT", 10)
    rc, status, log = run_case(world, Missing, steps={3, 4})
    assert rc == 1 and status[3] == "失敗" and status[4] == "尚未執行", log
    assert "未觸及" not in log and world.pid == 4000


@pytest.mark.parametrize("bad", ["", "0", "1", "5", "3,3", "1,3", "2,"])
def test_invalid_steps_are_refused_before_workstation_lookup(bad):
    with pytest.raises(argparse.ArgumentTypeError):
        p5.selected_steps(bad)


def test_p5_package_is_bound_to_the_verified_demo_and_rejects_a_same_login_switch(world):
    from test_edge_drill import DEMO_SRV

    class SwitchServer(p5.Acceptance):
        def _restart_check(self, *args):
            for entry in self.desk.manifest(self.drill_version)["entries"]:
                if entry["pipeline"] in p5.PIPES:
                    assert entry["account_binding"] == {"server": DEMO_SRV, "logins": [DEMO]}
            state = self.poll()
            state["gateway"]["account"]["server"] = "Another-Demo"
            self._verify_account(state)

    rc, status, log = run_case(world, SwitchServer, steps={4})
    assert rc == 1 and status[4] == "失敗" and "演練帳戶已切換" in log, log
    assert world.pid == 4000
