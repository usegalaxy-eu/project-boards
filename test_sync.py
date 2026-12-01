import io
import json
import os
import unittest
from unittest import mock

import yaml

from sync import gql, owner_of, owner_to_set, plan_card, route, skipped_by_label

with open("boards.yml") as f:
    CFG = yaml.safe_load(f)
DEV = next(b for b in CFG["boards"] if b["name"] == "Dev Tasks")


def pr(draft=False, status=None, on_board=True, was_on_board=False):
    """A PR, and the board's active cards (status None = card without status)."""
    node = {"__typename": "PullRequest", "id": "C", "isDraft": draft,
            "timelineItems": {"nodes": [{"project": {"id": "P"}}] if was_on_board or on_board else []}}
    return node, {"C": {"id": "I", "status": status}} if on_board else {}


def plan(args, board=DEV):
    node, cards = args
    return plan_card(node, board, "P", cards)


class Route(unittest.TestCase):
    def board(self, repo):
        b = route(repo, CFG)
        return b and b["name"]

    def test_routing(self):
        self.assertEqual(self.board("galaxyproject/galaxy"), "Dev Tasks")
        self.assertEqual(self.board("usegalaxy-eu/galaxy-social"), "Dev Tasks")  # catch-all
        self.assertIsNone(self.board("jmchilton/galaxy-tool-util-ts"))  # outside repos only by name
        self.assertEqual(self.board("usegalaxy-eu/infrastructure-playbook"), "Admin Tasks")
        self.assertEqual(self.board("usegalaxy-eu/ansible-cvmfs"), "Admin Tasks")
        self.assertEqual(self.board("bgruening/galaxytools"), "Tools")  # claimed by Tools, not Dev
        self.assertEqual(self.board("usegalaxy-eu/docker-qgis"), "Tools")
        self.assertIsNone(self.board("usegalaxy-eu/FAIRyMAGs"))  # paper repo
        self.assertIsNone(self.board("galaxyproject/tools-iuc"))  # SIG board handles it
        self.assertIsNone(self.board("usegalaxy-eu/issues"))
        self.assertIsNone(self.board("arash77/galaxy-social-main"))  # personal fork
        self.assertIsNone(self.board("A4F-Tech/soac"))


class Plan(unittest.TestCase):
    def test_new_cards(self):
        self.assertEqual(plan(pr(draft=True, on_board=False)), (True, "In progress"))
        self.assertEqual(plan(pr(on_board=False)), (True, "In review"))
        issue = {"__typename": "Issue", "id": "C", "timelineItems": {"nodes": [{}, {"project": None}]}}  # other events, unreadable board
        self.assertEqual(plan_card(issue, DEV, "P", {}), (True, None))

    def test_moves_only_from_allowed_statuses(self):
        self.assertEqual(plan(pr(status="🗂️ Backlog")), (False, "In review"))
        self.assertEqual(plan(pr(status="👨🏻‍💻 In progress")), (False, "In review"))
        self.assertEqual(plan(pr(status=None)), (False, "In review"))
        self.assertEqual(plan(pr(status="⛔️ Blocked")), (False, None))
        self.assertEqual(plan(pr(status="✅ Done")), (False, None))
        self.assertEqual(plan(pr(draft=True, status="👀 In review")), (False, None))  # never backwards

    def test_leaves_archived_removed_and_correct_cards_alone(self):
        # not among the active cards, but added before: archived or removed by hand
        self.assertEqual(plan(pr(on_board=False, was_on_board=True)), (False, None))
        self.assertEqual(plan(pr(status="👀 In review")), (False, None))

    def test_add_only_board_never_moves(self):
        self.assertEqual(plan(pr(status="🗂️ Backlog"), dict(DEV, mode="add")), (False, None))




class Gql(unittest.TestCase):
    def call(self, tolerate):
        body = {"data": {"x": None}, "errors": [{"type": "FORBIDDEN"}]}
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "t"}), \
                mock.patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(body).encode())):
            return gql("q", tolerate=tolerate)

    def test_only_search_tolerates_forbidden(self):
        self.assertEqual(self.call(True), {"x": None})
        with self.assertRaises(RuntimeError):
            self.call(False)  # a failed mutation must not count as a change


class Label(unittest.TestCase):
    def node(self, kind, labels, repo="usegalaxy-eu/galaxy-social"):
        return {"__typename": kind, "repository": {"nameWithOwner": repo}, "labels": {"nodes": [{"name": l} for l in labels]}}

    def test_galaxy_social_needs_code_change(self):
        self.assertTrue(skipped_by_label(self.node("PullRequest", []), DEV))  # a social post
        self.assertFalse(skipped_by_label(self.node("PullRequest", ["code change"]), DEV))
        self.assertFalse(skipped_by_label(self.node("Issue", []), DEV))  # issues are not posts
        self.assertFalse(skipped_by_label(self.node("PullRequest", [], "galaxyproject/galaxy"), DEV))


class Owner(unittest.TestCase):
    PEOPLE = ["arash77", "itisAliRH", "davelopez", "domgz"]

    def node(self, kind, author, assignees=()):
        return {"__typename": kind, "author": {"login": author}, "assignees": {"nodes": [{"login": a} for a in assignees]}}

    def test_owner_of(self):
        self.assertEqual(owner_of(self.node("PullRequest", "arash77", ["davelopez"]), self.PEOPLE), "arash77")  # author first
        self.assertEqual(owner_of(self.node("PullRequest", "dannon", ["ItisAliRH"]), self.PEOPLE), "itisAliRH")
        self.assertEqual(owner_of(self.node("Issue", "itisAliRH", ["davelopez"]), self.PEOPLE), "davelopez")  # issues: assignee
        self.assertIsNone(owner_of(self.node("Issue", "arash77", ["someone"]), self.PEOPLE))

    def test_falls_back_to_who_added_the_card(self):
        self.assertEqual(owner_of(self.node("Issue", "paulzierep"), self.PEOPLE, "DOMGZ"), "domgz")
        self.assertIsNone(owner_of(self.node("Issue", "paulzierep"), self.PEOPLE, "bgruening"))  # nobody on the team
        draft = {"__typename": "DraftIssue", "assignees": {"nodes": []}}
        self.assertEqual(owner_of(draft, self.PEOPLE, "davelopez"), "davelopez")

    def test_keeps_an_owner_that_is_set(self):
        pr = self.node("PullRequest", "arash77")
        self.assertEqual(owner_to_set(pr, DEV, None, self.PEOPLE), "arash77")  # new card
        self.assertEqual(owner_to_set(pr, DEV, {"owner": None}, self.PEOPLE), "arash77")
        self.assertIsNone(owner_to_set(pr, DEV, {"owner": "davelopez"}, self.PEOPLE))
        self.assertIsNone(owner_to_set(pr, dict(DEV, set_owner=False), None, self.PEOPLE))


if __name__ == "__main__":
    unittest.main()
