from unittest.mock import Mock

import pytest
import requests

from ops.egress_watchdog import CHECKS, Runtime, save_state, tick


def runtime(routes, nodes=(False, True)):
    return Mock(nodes=["primary", "backup"], route_ok=Mock(side_effect=routes),
                current=Mock(return_value="primary"), node_ok=Mock(side_effect=lambda n: dict(zip(["primary", "backup"], nodes))[n]))


def test_healthy_and_single_failure_do_not_switch_or_restart():
    rt = runtime([True, False])
    state = tick(rt, {}, 1000, Mock())
    assert state["status"] == "healthy"
    state = tick(rt, state, 1030, Mock())
    assert state["status"] == "degraded" and state["failures"] == 1
    rt.select.assert_not_called()
    rt.restart.assert_not_called()


def test_two_failures_switch_only_to_fully_healthy_backup_then_check_actual_route():
    rt = runtime([False, True])
    state = tick(rt, {"failures": 1}, 1000, Mock())
    assert state["status"] == "switched" and state["failures"] == 0
    rt.select.assert_called_once_with("backup")
    assert state["selected_slot"] == 2
    rt.restart.assert_not_called()


def test_recovered_primary_does_not_trigger_unnecessary_failback():
    rt = runtime([True])
    state = tick(rt, {"status": "switched", "selected_slot": 2}, 1000, Mock())
    assert state["status"] == "healthy" and state["selected_slot"] == 2
    rt.select.assert_not_called()


def test_all_nodes_down_restart_is_rate_limited_and_recorded_before_restart():
    persisted = []
    rt = runtime([False, False, False], (False, False))
    rt.restart.side_effect = lambda: persisted[-1]["last_restart"] == 1000 or pytest.fail("cooldown not persisted")
    state = tick(rt, {"failures": 2}, 1000, lambda s: persisted.append(dict(s)))
    assert state["status"] == "unavailable" and rt.restart.call_count == 1
    state = tick(rt, state, 1030, Mock())
    assert rt.restart.call_count == 1
    rt.select.assert_not_called()


def test_dead_controller_can_restart_proxy_and_recover():
    rt = runtime([False, True])
    rt.current.side_effect = requests.ConnectionError("private token")
    state = tick(rt, {"failures": 2}, 1000, Mock())
    assert state["status"] == "recovered" and state["failures"] == 0
    assert "private token" not in str(state)
    rt.restart.assert_called_once()


def test_failed_switch_does_not_claim_recovery():
    rt = runtime([False, False])
    state = tick(rt, {"failures": 1}, 1000, Mock())
    assert state["status"] == "unavailable"
    rt.restart.assert_not_called()


def test_changed_allowlist_does_not_restart_or_override_operator_changes():
    rt = runtime([False])
    rt.current.side_effect = ValueError("changed group")
    state = tick(rt, {"failures": 4}, 1000, Mock())
    assert state["status"] == "configuration_changed"
    rt.select.assert_not_called()
    rt.restart.assert_not_called()


def test_failed_restart_cooldown_survives_next_cycle():
    rt = runtime([False, False], (False, False))
    rt.restart.side_effect = RuntimeError("private upstream details")
    state = tick(rt, {"failures": 2}, 1000, Mock())
    assert state["status"] == "unavailable" and state["last_restart"] == 1000
    assert "private" not in str(state)
    tick(rt, state, 1050, Mock())
    assert rt.restart.call_count == 1


def test_delay_success_with_unexpected_http_response_is_not_healthy():
    rt = Runtime({"secret": "test-only", "nodes": ["primary", "backup"]})
    rt.api = Mock(side_effect=[{"delay": 10}] * 3 + [{"extra": {url: {"alive": i != 1} for i, (url, _, _) in enumerate(CHECKS)}}])
    assert rt.node_ok("backup") is False


def test_unknown_node_cannot_be_selected():
    rt = Runtime({"secret": "test-only", "nodes": ["primary", "backup"]})
    rt.api = Mock()
    with pytest.raises(ValueError):
        rt.select("unapproved-node")
    rt.api.assert_not_called()


def test_state_is_written_atomically(tmp_path):
    path = tmp_path / "state.json"
    save_state({"status": "unavailable", "last_restart": 1000}, path)
    assert '"last_restart": 1000' in path.read_text()
    assert not path.with_suffix(".new").exists()
