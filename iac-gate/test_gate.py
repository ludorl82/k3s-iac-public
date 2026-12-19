"""Offline tests for gate.py: main() runs for real, git, Argo CD, Kuma and ntfy are fakes.

    python3 -m unittest discover -s iac-gate -p 'test_*.py' -v

What they pin down (2026-11-15): an app's health belongs to the NEWEST change that
touched it. Two bumps of bob-livekit landed minutes apart, python 3.15 broke it, and
the gate reverted BOTH (and blocked both for 30 days) because each was judged against
the same Degraded app inside one run. Since then at most one commit per app is
reverted per run, and an older commit waits for the newest change to settle.
"""
import datetime as dt
import json
import os
import tempfile
import unittest
from unittest import mock

import gate

NOW = dt.datetime(2026, 11, 15, 11, 30, tzinfo=dt.timezone.utc)
BUMP = "chore(deps): update {} docker tag"
GATE = "iac-gate (k3s)"


def ago(minutes):
    return NOW - dt.timedelta(minutes=minutes)


def bump(sha, minutes, apps, what="x"):
    """A Renovate commit, `minutes` old, touching `apps`."""
    return {"sha": sha, "when": ago(minutes), "author": "Ludovic Lamarre", "subject": BUMP.format(what), "apps": apps}


def gate_revert(sha, minutes, apps, of):
    """The gate's own revert: not watched, but it IS the newest change on the app."""
    return {"sha": sha, "when": ago(minutes), "author": GATE, "subject": f"revert: {of}", "apps": apps}


class Run:
    """gate.main() against a fake world. `commits` are newest first."""

    def __init__(self, commits, health, deployed, answered=()):
        self.commits = commits
        self.health = health          # {app: "Healthy" | "Degraded" | ...}
        self.deployed = set(deployed)  # shas Argo has synced
        self.answered = set(answered)
        self.reverted = []             # shas the gate reverted
        self.lines = []                # what it logged

    def _argo(self, name):
        return {"status": {"health": {"status": self.health[name]},
                           "sync": {"revision": "synced"},
                           "operationState": {"phase": "Succeeded"}}}

    def _revert(self, sha, subject, reasons):
        self.reverted.append(sha)
        return "reverted"

    def go(self):
        by_sha = {c["sha"]: c for c in self.commits}
        rows = [(c["sha"], c["when"], c["author"], c["subject"]) for c in self.commits]
        apps = sorted({a for c in self.commits for a in c["apps"]})
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({}, f)
        try:
            with mock.patch.multiple(
                gate,
                NOW=NOW, APPS_JSON=f.name,
                clone=lambda: None, prune_blocks=lambda: 0,
                app_paths=lambda: {a: a for a in apps},
                commits=lambda: (rows, self.answered),
                kuma_beats=lambda: {},
                touched_apps=lambda sha, paths: (by_sha[sha]["apps"], []),
                argo_app=self._argo,
                is_ancestor=lambda sha, rev: sha in self.deployed,
                revert=self._revert,
                kuma_push=lambda *a, **k: None,
                ntfy=lambda *a, **k: None,
                log=lambda *a, **k: self.lines.append(" ".join(str(x) for x in a)),
            ):
                gate.main()
        finally:
            os.unlink(f.name)
        return self

    def said(self, sha, word):
        return any(l.startswith(sha[:8]) and word in l for l in self.lines)


class OneRevertPerApp(unittest.TestCase):
    def test_python_and_sip_together_only_the_newest_is_reverted(self):
        # 2026-11-15: sip (30 min), python (25 min), same app, Degraded.
        r = Run([bump("python000", 25, ["bob-livekit"], "python"), bump("sip00000", 30, ["bob-livekit"], "sip")],
                {"bob-livekit": "Degraded"}, {"python000", "sip00000"}).go()
        self.assertEqual(r.reverted, ["python000"])
        self.assertTrue(r.said("sip00000", "deferred"), r.lines)

    def test_two_apps_are_independent(self):
        r = Run([bump("aaaaaaaa", 25, ["app-a"]), bump("bbbbbbbb", 30, ["app-b"])],
                {"app-a": "Degraded", "app-b": "Degraded"}, {"aaaaaaaa", "bbbbbbbb"}).go()
        self.assertEqual(sorted(r.reverted), ["aaaaaaaa", "bbbbbbbb"])

    def test_a_commit_on_two_apps_defers_older_ones_on_either(self):
        # x (newest) touches A and B; only A is red. Reverting x changes B too,
        # so y, which only touches B, must wait for it.
        r = Run([bump("xxxxxxxx", 25, ["app-a", "app-b"]), bump("yyyyyyyy", 30, ["app-b"])],
                {"app-a": "Degraded", "app-b": "Healthy"}, {"xxxxxxxx", "yyyyyyyy"}).go()
        self.assertEqual(r.reverted, ["xxxxxxxx"])
        self.assertTrue(r.said("yyyyyyyy", "deferred"), r.lines)


class OlderCommitsAfterTheRevert(unittest.TestCase):
    """Next runs: the revert is now the newest change on the app."""

    def commits(self, revert_minutes):
        return [gate_revert("revert000", revert_minutes, ["bob-livekit"], "python"),
                bump("python000", 25, ["bob-livekit"], "python"),
                bump("sip00000", 30, ["bob-livekit"], "sip")]

    def run_(self, health, revert_minutes, deployed=("revert000", "python000", "sip00000")):
        return Run(self.commits(revert_minutes), {"bob-livekit": health}, deployed, answered={"python000"}).go()

    def test_app_healthy_once_the_revert_settled_the_older_one_is_green(self):
        r = self.run_("Healthy", 20)
        self.assertEqual(r.reverted, [])
        self.assertTrue(r.said("sip00000", "green"), r.lines)

    def test_app_still_degraded_the_older_one_is_next(self):
        r = self.run_("Degraded", 20)
        self.assertEqual(r.reverted, ["sip00000"])

    def test_nothing_is_judged_while_the_revert_is_rolling_out(self):
        r = self.run_("Degraded", 5)
        self.assertEqual(r.reverted, [])
        self.assertTrue(r.said("sip00000", "deferred"), r.lines)

    def test_nothing_is_judged_until_the_revert_is_deployed(self):
        r = self.run_("Degraded", 20, deployed=("python000", "sip00000"))
        self.assertEqual(r.reverted, [])
        self.assertTrue(r.said("sip00000", "deferred"), r.lines)


class NewestChangeStillSettling(unittest.TestCase):
    def test_older_commit_waits_for_a_newest_one_that_is_too_young_to_judge(self):
        r = Run([bump("python000", 5, ["bob-livekit"], "python"), bump("sip00000", 30, ["bob-livekit"], "sip")],
                {"bob-livekit": "Degraded"}, {"python000", "sip00000"}).go()
        self.assertEqual(r.reverted, [])
        self.assertTrue(r.said("sip00000", "deferred"), r.lines)

    def test_older_commit_waits_for_a_newest_one_not_deployed_yet(self):
        r = Run([bump("python000", 25, ["bob-livekit"], "python"), bump("sip00000", 30, ["bob-livekit"], "sip")],
                {"bob-livekit": "Degraded"}, {"sip00000"}).go()
        self.assertEqual(r.reverted, [])
        self.assertTrue(r.said("sip00000", "deferred"), r.lines)


class WhatDidNotChange(unittest.TestCase):
    def test_a_single_red_commit_is_reverted(self):
        r = Run([bump("only0000", 25, ["bob-livekit"])], {"bob-livekit": "Degraded"}, {"only0000"}).go()
        self.assertEqual(r.reverted, ["only0000"])

    def test_a_single_green_commit_is_kept(self):
        r = Run([bump("only0000", 25, ["bob-livekit"])], {"bob-livekit": "Healthy"}, {"only0000"}).go()
        self.assertEqual(r.reverted, [])
        self.assertTrue(r.said("only0000", "green"), r.lines)

    def test_two_healthy_commits_on_one_app_are_both_green(self):
        r = Run([bump("new00000", 25, ["bob-livekit"]), bump("old00000", 30, ["bob-livekit"])],
                {"bob-livekit": "Healthy"}, {"new00000", "old00000"}).go()
        self.assertEqual(r.reverted, [])
        self.assertTrue(r.said("new00000", "green") and r.said("old00000", "green"), r.lines)


class LatestTouches(unittest.TestCase):
    def test_the_gates_own_revert_counts_as_the_newest_change(self):
        rows = [("revert000", ago(20), GATE, "revert: x"), ("python000", ago(25), "L", "chore(deps): p")]
        touched = {"revert000": ["bob-livekit"], "python000": ["bob-livekit", "frigate"]}
        with mock.patch.object(gate, "touched_apps", lambda sha, paths: (touched[sha], [])):
            latest = gate.latest_touches(rows, {})
        self.assertEqual(latest["bob-livekit"][0], "revert000")
        self.assertEqual(latest["frigate"][0], "python000")


if __name__ == "__main__":
    unittest.main()
