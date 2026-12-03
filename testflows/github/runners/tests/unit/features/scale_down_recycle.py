"""Tests that scale_down's recycle path dispatches through the CloudProvider
abstraction (provider-agnostic), rather than calling native cloud SDK methods.

These lock in the Phase 1 refactor (provider-abstracted recycle path) and the
provider-aware SSH-key ownership check: a server is only recycled/deleted after
verifying its stored SSH-key name (read via the provider's own tag) matches one
of this controller's keys for that provider.
"""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from github.GithubException import UnknownObjectException
from testflows.core import *

from testflows.github.runners.cloud_provider import ProviderServer, RetirementResult
from testflows.github.runners.scale_down import (
    delete_recyclable_server,
    get_fresh_recyclable_server,
    recycle_server,
    server_has_registered_runner,
    try_remove_idle_runner,
    unused_runner_action,
)
from testflows.github.runners.constants import (
    recycle_timestamp_label,
    recycle_server_name_prefix,
)


def _server(name, server_type="cx22", location="nbg1"):
    return ProviderServer(
        id="id-" + name,
        name=name,
        status="off",
        public_ipv4="1.2.3.4",
        private_ipv4=None,
        labels={},
        server_type=server_type,
        location=location,
        created=datetime.now(timezone.utc),  # fresh -> age minutes ~0
    )


def _lookup(provider, *servers):
    by_name = {server.name: server for server in servers}
    provider.get_server.side_effect = lambda name: by_name.get(name)
    return provider


def _provider(stored_ssh_key_name, name="hetzner"):
    """A mock provider whose stored SSH-key name is controllable per test."""
    provider = MagicMock(recycle_grace_period=None)
    provider.name = name
    provider.has_matching_ssh_key.side_effect = (
        lambda server, key_names: stored_ssh_key_name in key_names
    )
    provider.is_recycle_claimed.return_value = False
    provider.retire_runner_server.return_value = RetirementResult(
        "pooled", "server"
    )
    return provider




def _ssh_keys(*names, provider_name="hetzner"):
    keys = []
    for n in names:
        k = MagicMock()
        k.name = n
        keys.append(k)
    return {provider_name: keys}


@TestScenario
def retirement_is_delegated_to_provider(self):
    """Scale-down delegates the complete retirement transition."""
    provider = _provider(stored_ssh_key_name="mykey")
    server = _server("github-runner-1-0-cx22")
    with When("recycle_server runs on a fresh, owned, non-recycle server"):
        recycle_server(
            reason="powered_off",
            server=server,
            provider=provider,
            ssh_key_names={"mykey"},
            end_of_life=60,
            recycle_grace_period=0,
        )
    with Then("it passes policy and ownership context to the provider"):
        provider.retire_runner_server.assert_called_once_with(
            server,
            reason="powered_off",
            recycle_enabled=True,
            ssh_key_names={"mykey"},
            end_of_life=60,
            recycle_grace_period=0,
        )


@TestScenario
def retirement_failure_records_metric(self):
    provider = _provider(stored_ssh_key_name="mykey")
    provider.retire_runner_server.side_effect = RuntimeError("delete failed")
    server = _server("github-runner-1-0-cx22")
    with patch(
        "testflows.github.runners.scale_down.metrics.record_scale_down_failure"
    ) as record_failure:
        result = recycle_server(
            reason="zombie",
            server=server,
            provider=provider,
            ssh_key_names={"mykey"},
            end_of_life=50,
            recycle_grace_period=0,
        )
    assert result.action == "failed"
    record_failure.assert_called_once()
    assert record_failure.call_args.kwargs["error_type"] == "retire_zombie_failed"


@TestScenario
def unmanaged_retirement_is_logged(self):
    """An unmanaged (unowned) retirement emits a diagnostic naming the mismatch.

    Regression guard: a silent 'unmanaged' result is what turned a fleet-wide
    ownership break into an invisible SBS-quota deadlock. The wrapper must log
    the stored ssh-key vs the controller's owned keys.
    """
    provider = _provider(stored_ssh_key_name="theirkey")
    provider.retire_runner_server.return_value = RetirementResult("unmanaged", "server")
    provider.get_server_ssh_key_name.return_value = "theirkey"
    server = _server("github-runner-1-0-cx22")
    with When("the provider reports the server unmanaged"), patch(
        "testflows.github.runners.scale_down.Action"
    ) as action:
        result = recycle_server(
            reason="powered_off",
            server=server,
            provider=provider,
            ssh_key_names={"mykey"},
            end_of_life=60,
            recycle_grace_period=0,
        )
    with Then("it returns unmanaged and logs the stored key vs owned keys"):
        assert result.action == "unmanaged"
        messages = " ".join(str(c.args[0]) for c in action.call_args_list if c.args)
        assert "unmanaged" in messages, messages
        assert "theirkey" in messages, messages  # server's stored ssh-key
        assert "mykey" in messages, messages  # controller's owned keys


@TestScenario
def managed_retirement_is_not_logged_as_unmanaged(self):
    """A normal (owned) retirement does not emit the unmanaged diagnostic."""
    provider = _provider(stored_ssh_key_name="mykey")  # default result is "pooled"
    server = _server("github-runner-1-0-cx22")
    with When("recycle_server runs on an owned server"), patch(
        "testflows.github.runners.scale_down.Action"
    ) as action:
        recycle_server(
            reason="powered_off",
            server=server,
            provider=provider,
            ssh_key_names={"mykey"},
            end_of_life=60,
            recycle_grace_period=0,
        )
    with Then("no unmanaged diagnostic is logged"):
        messages = " ".join(str(c.args[0]) for c in action.call_args_list if c.args)
        assert "unmanaged" not in messages, messages


@TestScenario
def found_server_is_recycled(self):
    """A resolved server takes the recycle path regardless of runner status."""
    server = _server("github-runner-1-0-cx22")
    for status in ("online", "offline"):
        assert unused_runner_action(server, status) == "recycle", status


@TestScenario
def offline_runner_without_server_is_deregistered(self):
    """A dead (offline) runner whose server is gone is deregistered.

    Regression guard: reaped ephemeral runners never self-deregister and
    GitHub's offline cleanup takes weeks, so scale_down must remove them.
    """
    assert unused_runner_action(None, "offline") == "deregister"


@TestScenario
def online_runner_without_server_is_left_alone(self):
    """An online runner with no server is left alone, never deregistered.

    Regression guard: this is the case that broke fleets — an idle/waiting
    (or another controller's) runner must not be deregistered on a lookup miss.
    """
    assert unused_runner_action(None, "online") == "leave"


@TestScenario
def delete_recyclable_resolves_provider_per_server(self):
    """delete_recyclable_server deletes the picked server via its own provider."""
    provider = MagicMock(recycle_grace_period=None)
    provider.is_recycle_claimed.return_value = False
    provider.reserve_recycled_server.return_value = True
    s1 = _server(f"{recycle_server_name_prefix}one")
    s2 = _server(f"{recycle_server_name_prefix}two")
    _lookup(provider, s1, s2)
    with When("delete_recyclable_server is called with ProviderServers"):
        deleted = delete_recyclable_server(
            server_name="github-runner-9-0-cx22",
            recyclable_servers=[(s1, provider), (s2, provider)],
            provider_prices={},  # random pick
            recycle_grace_period=0,
        )
    with Then("exactly one server is deleted through the provider"):
        assert provider.delete_server.call_count == 1, provider.delete_server.call_count
        assert deleted in (s1.name, s2.name), deleted


@TestScenario
def delete_recyclable_skips_already_reserved_servers(self):
    """A candidate another worker already reserved is skipped for the next one."""
    provider = MagicMock(recycle_grace_period=None)
    provider.is_recycle_claimed.return_value = False
    # First reservation attempt loses the race; the next one wins.
    provider.reserve_recycled_server.side_effect = [False, True]
    s1 = _server(f"{recycle_server_name_prefix}one")
    s2 = _server(f"{recycle_server_name_prefix}two")
    _lookup(provider, s1, s2)
    with When("one candidate cannot be reserved"):
        deleted = delete_recyclable_server(
            server_name="github-runner-9-0-cx22",
            recyclable_servers=[(s1, provider), (s2, provider)],
            provider_prices={},
            recycle_grace_period=0,
        )
    with Then("it falls through to a candidate it can reserve"):
        assert provider.delete_server.call_count == 1, provider.delete_server.call_count
        assert deleted in (s1.name, s2.name), deleted


@TestScenario
def delete_recyclable_returns_none_when_all_reserved(self):
    """If every candidate is reserved, nothing is deleted."""
    provider = MagicMock(recycle_grace_period=None)
    provider.is_recycle_claimed.return_value = False
    provider.reserve_recycled_server.return_value = False
    s1 = _server(f"{recycle_server_name_prefix}one")
    with When("no candidate can be reserved"):
        deleted = delete_recyclable_server(
            server_name="github-runner-9-0-cx22",
            recyclable_servers=[(s1, provider)],
            provider_prices={},
            recycle_grace_period=0,
        )
    with Then("nothing is deleted and no name is returned"):
        assert deleted is None
        provider.delete_server.assert_not_called()


@TestScenario
def delete_recyclable_excludes_claimed_servers(self):
    """A server currently being activated (claimed) is never chosen for deletion."""
    provider = MagicMock(recycle_grace_period=None)
    provider.reserve_recycled_server.return_value = True
    claimed = _server(f"{recycle_server_name_prefix}claimed")
    free = _server(f"{recycle_server_name_prefix}free")
    _lookup(provider, claimed, free)
    provider.is_recycle_claimed.side_effect = lambda s: s.name == claimed.name
    with When("one of the candidates is reserved for activation"):
        deleted = delete_recyclable_server(
            server_name="github-runner-9-0-cx22",
            recyclable_servers=[(claimed, provider), (free, provider)],
            provider_prices={},
            recycle_grace_period=0,
        )
    with Then("only the unclaimed server is eligible for deletion"):
        assert deleted == free.name, deleted
        provider.delete_server.assert_called_once_with(free)


@TestScenario
def delete_recyclable_respects_per_provider_grace_override(self):
    """A provider's own recycle_grace_period overrides the passed global grace.

    A server recycled 100s ago is inside a provider's 300s grace, so eviction
    retains it even though the 60s global grace has elapsed.
    """
    import time as _time

    provider = MagicMock(recycle_grace_period=None)
    provider.name = "scaleway"
    provider.recycle_grace_period = 300
    provider.is_recycle_claimed.return_value = False
    provider.reserve_recycled_server.return_value = True
    provider.get_server_tag.return_value = str(int(_time.time()) - 100)
    s = _server(f"{recycle_server_name_prefix}one")
    with When("eviction runs with a 60s global grace"):
        deleted = delete_recyclable_server(
            server_name="github-runner-9-0-cx22",
            recyclable_servers=[(s, provider)],
            provider_prices={},
            recycle_grace_period=60,
        )
    with Then("the provider's longer grace retains it"):
        assert deleted is None, deleted
        provider.delete_server.assert_not_called()


@TestScenario
def delete_recyclable_provider_grace_applies_when_global_disabled(self):
    """A provider's grace still holds when the global grace is disabled (0).

    Regression: the grace check used to sit behind `if global > 0`, so a
    provider override was bypassed whenever the global grace was 0 or None and
    the candidate could be deleted too early.
    """
    import time as _time

    provider = MagicMock(recycle_grace_period=None)
    provider.name = "scaleway"
    provider.recycle_grace_period = 300
    provider.is_recycle_claimed.return_value = False
    provider.reserve_recycled_server.return_value = True
    provider.get_server_tag.return_value = str(int(_time.time()) - 100)
    s = _server(f"{recycle_server_name_prefix}one")
    with When("eviction runs with the global grace disabled (0)"):
        deleted = delete_recyclable_server(
            server_name="github-runner-9-0-cx22",
            recyclable_servers=[(s, provider)],
            provider_prices={},
            recycle_grace_period=0,
        )
    with Then("the provider's own grace still retains it"):
        assert deleted is None, deleted
        provider.delete_server.assert_not_called()


@TestScenario
def delete_recyclable_deletes_when_no_grace_anywhere(self):
    """Global disabled and no provider override means immediate eligibility."""
    provider = MagicMock(recycle_grace_period=None)
    provider.name = "scaleway"
    provider.recycle_grace_period = None
    provider.is_recycle_claimed.return_value = False
    provider.reserve_recycled_server.return_value = True
    s = _server(f"{recycle_server_name_prefix}one")
    _lookup(provider, s)
    deleted = delete_recyclable_server(
        server_name="github-runner-9-0-cx22",
        recyclable_servers=[(s, provider)],
        provider_prices={},
        recycle_grace_period=0,
    )
    with Then("the candidate is deleted without stamping a recycle timestamp"):
        assert deleted == s.name, deleted
        provider.delete_server.assert_called_once_with(s)
        provider.set_server_tags.assert_not_called()


@TestScenario
def delete_recyclable_uses_global_grace_without_override(self):
    """With no provider override, the passed global grace applies."""
    import time as _time

    provider = MagicMock(recycle_grace_period=None)
    provider.name = "scaleway"
    provider.recycle_grace_period = None
    provider.is_recycle_claimed.return_value = False
    provider.reserve_recycled_server.return_value = True
    provider.get_server_tag.return_value = str(int(_time.time()) - 100)
    s = _server(f"{recycle_server_name_prefix}one")
    _lookup(provider, s)
    deleted = delete_recyclable_server(
        server_name="github-runner-9-0-cx22",
        recyclable_servers=[(s, provider)],
        provider_prices={},
        recycle_grace_period=60,
    )
    assert deleted == s.name, deleted
    provider.delete_server.assert_called_once_with(s)


@TestScenario
def delete_recyclable_falls_back_to_random_across_currencies(self):
    """Mixed provider currencies disable price comparison and force a random pick."""
    p_eur = MagicMock()
    p_eur.name = "hetzner"
    p_usd = MagicMock()
    p_usd.name = "aws"
    for p in (p_eur, p_usd):
        p.recycle_grace_period = None
        p.is_recycle_claimed.return_value = False
        p.reserve_recycled_server.return_value = True
    s1 = _server(f"{recycle_server_name_prefix}one")
    s2 = _server(f"{recycle_server_name_prefix}two")
    _lookup(p_eur, s1)
    _lookup(p_usd, s2)
    prices = {
        "hetzner": {"currency": "EUR", "prices": {"cx22": {"nbg1": 5.0}}},
        "aws": {"currency": "USD", "prices": {"cx22": {"nbg1": 5.0}}},
    }
    with When("candidates span two currencies"), patch(
        "testflows.github.runners.scale_down.random.shuffle"
    ) as shuffle:
        delete_recyclable_server(
            server_name="github-runner-9-0-cx22",
            recyclable_servers=[(s1, p_eur), (s2, p_usd)],
            provider_prices=prices,
            recycle_grace_period=0,
        )
    with Then("prices are not compared across currencies (random pick)"):
        shuffle.assert_called_once()


@TestScenario
def delete_recyclable_uses_price_order_within_one_currency(self):
    """A single currency keeps the cheapest ordering rather than shuffling."""
    provider = MagicMock(recycle_grace_period=None)
    provider.name = "hetzner"
    provider.is_recycle_claimed.return_value = False
    provider.reserve_recycled_server.return_value = True
    s1 = _server(f"{recycle_server_name_prefix}one")
    s2 = _server(f"{recycle_server_name_prefix}two")
    _lookup(provider, s1, s2)
    prices = {"hetzner": {"currency": "EUR", "prices": {"cx22": {"nbg1": 5.0}}}}
    with When("all candidates share one currency"), patch(
        "testflows.github.runners.scale_down.random.shuffle"
    ) as shuffle:
        delete_recyclable_server(
            server_name="github-runner-9-0-cx22",
            recyclable_servers=[(s1, provider), (s2, provider)],
            provider_prices=prices,
            recycle_grace_period=0,
        )
    with Then("the cheapest ordering is used, not a shuffle"):
        shuffle.assert_not_called()


def _github_404():
    return UnknownObjectException(404, {"message": "Not Found"}, None)


def _runner(busy=False, runner_id=7):
    runner = MagicMock()
    runner.id = runner_id
    runner.busy = busy
    return runner


def _fresh_provider(server):
    provider = MagicMock()
    provider.get_server.return_value = server
    return provider


@TestScenario
def remove_idle_runner_skips_busy(self):
    """A runner that is busy at re-check must not be removed or treated as gone."""
    repo = MagicMock()
    runner = _runner()
    repo.get_self_hosted_runner.return_value = _runner(busy=True)
    with Then("busy is False and GitHub remove is not attempted"):
        assert try_remove_idle_runner(repo, runner) is False
        repo.remove_self_hosted_runner.assert_not_called()


@TestScenario
def remove_idle_runner_removes_when_idle(self):
    """An idle re-check plus a successful GitHub remove is the atomic go-ahead."""
    repo = MagicMock()
    runner = _runner()
    repo.get_self_hosted_runner.return_value = _runner(busy=False)
    repo.remove_self_hosted_runner.return_value = True
    with Then("the runner is gone and remove was called"):
        assert try_remove_idle_runner(repo, runner) is True
        repo.remove_self_hosted_runner.assert_called_once_with(runner)


@TestScenario
def remove_idle_runner_already_gone_is_safe(self):
    """A 404 on re-check means the runner is already gone; treat as removed."""
    repo = MagicMock()
    runner = _runner()
    repo.get_self_hosted_runner.side_effect = _github_404()
    with Then("already-gone is True and remove is not attempted"):
        assert try_remove_idle_runner(repo, runner) is True
        repo.remove_self_hosted_runner.assert_not_called()


@TestScenario
def remove_idle_runner_refused_but_still_present_is_kept(self):
    """GitHub refused the remove and the runner is still there: keep the server."""
    repo = MagicMock()
    runner = _runner()
    repo.get_self_hosted_runner.side_effect = [_runner(busy=False), _runner(busy=True)]
    repo.remove_self_hosted_runner.return_value = False
    with Then("refused-and-present is False"):
        assert try_remove_idle_runner(repo, runner) is False


@TestScenario
def remove_idle_runner_refused_because_already_gone_is_safe(self):
    """GitHub refused the remove but a second lookup 404s: treat as removed."""
    repo = MagicMock()
    runner = _runner()
    repo.get_self_hosted_runner.side_effect = [_runner(busy=False), _github_404()]
    repo.remove_self_hosted_runner.return_value = False
    with Then("refused-and-gone is True"):
        assert try_remove_idle_runner(repo, runner) is True


@TestScenario
def zombie_recheck_true_when_runner_registered(self):
    """A runner whose name starts with the server name means the zombie registered."""
    repo = MagicMock()
    runner = MagicMock()
    runner.name = "github-runner-1-0-cx22"
    repo.get_self_hosted_runners.return_value = [runner]
    assert server_has_registered_runner(repo, "github-runner-1-0-cx22") is True


@TestScenario
def zombie_recheck_false_when_no_runner(self):
    """No matching runner means the server is still unregistered."""
    repo = MagicMock()
    runner = MagicMock()
    runner.name = "github-runner-other-0-cx22"
    repo.get_self_hosted_runners.return_value = [runner]
    assert server_has_registered_runner(repo, "github-runner-1-0-cx22") is False


@TestScenario
def fresh_recyclable_returns_server_when_still_pooled(self):
    """Same id, still off, still recycle-named: the snapshot is still valid."""
    server = _server(f"{recycle_server_name_prefix}one")
    provider = _fresh_provider(server)
    assert get_fresh_recyclable_server(provider, server) is server


@TestScenario
def fresh_recyclable_none_when_missing(self):
    """Gone from the provider: do not delete from the stale snapshot."""
    server = _server(f"{recycle_server_name_prefix}one")
    provider = _fresh_provider(None)
    assert get_fresh_recyclable_server(provider, server) is None


@TestScenario
def fresh_recyclable_none_when_id_changed(self):
    """A different id under the same name is not the server we listed."""
    server = _server(f"{recycle_server_name_prefix}one")
    other = _server(f"{recycle_server_name_prefix}one")
    other.id = "other-id"
    provider = _fresh_provider(other)
    assert get_fresh_recyclable_server(provider, server) is None


@TestScenario
def fresh_recyclable_none_when_powered_on(self):
    """Scale-up has powered the server on: it is no longer recyclable."""
    listed = _server(f"{recycle_server_name_prefix}one")
    running = _server(f"{recycle_server_name_prefix}one")
    running.status = "running"
    provider = _fresh_provider(running)
    assert get_fresh_recyclable_server(provider, listed) is None


@TestScenario
def fresh_recyclable_none_when_renamed(self):
    """Scale-up has claimed and renamed the server: it is no longer recyclable."""
    listed = _server(f"{recycle_server_name_prefix}one")
    claimed = _server("github-runner-1-0-cx22")
    claimed.id = listed.id
    provider = _fresh_provider(claimed)
    assert get_fresh_recyclable_server(provider, listed) is None


@TestScenario
def delete_recyclable_skips_stale_powered_on_snapshot(self):
    """delete_recyclable_server must not delete a snapshot that is now running."""
    provider = MagicMock(recycle_grace_period=None)
    provider.is_recycle_claimed.return_value = False
    provider.reserve_recycled_server.return_value = True
    listed = _server(f"{recycle_server_name_prefix}one")
    running = _server(f"{recycle_server_name_prefix}one")
    running.status = "running"
    provider.get_server.return_value = running
    with When("the listed server has been powered on since the pass started"):
        deleted = delete_recyclable_server(
            server_name="github-runner-9-0-cx22",
            recyclable_servers=[(listed, provider)],
            provider_prices={},
            recycle_grace_period=0,
        )
    with Then("the stale snapshot is not deleted"):
        assert deleted is None
        provider.delete_server.assert_not_called()
        provider.release_recycled_server.assert_called_once_with(listed)


@TestScenario
def delete_recyclable_does_not_stamp_a_claimed_server(self):
    """A missing/renamed server must not receive a recycle timestamp."""
    provider = MagicMock(recycle_grace_period=60)
    provider.is_recycle_claimed.return_value = False
    provider.get_server_tag.return_value = None
    provider.get_server.return_value = None
    s = _server(f"{recycle_server_name_prefix}one")
    with When("grace needs a timestamp but the server is no longer recyclable"):
        deleted = delete_recyclable_server(
            server_name="github-runner-9-0-cx22",
            recyclable_servers=[(s, provider)],
            provider_prices={},
            recycle_grace_period=60,
        )
    with Then("no stamp and no delete"):
        assert deleted is None
        provider.set_server_tags.assert_not_called()
        provider.delete_server.assert_not_called()


@TestFeature
@Name("scale_down recycle")
def feature(self):
    """scale_down recycle path is provider-agnostic with provider-aware key checks."""
    for scenario in loads(current_module(), Scenario):
        scenario()
