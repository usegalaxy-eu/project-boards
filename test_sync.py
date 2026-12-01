import io
import json
import os
import unittest
from unittest import mock

import yaml

from sync import gql, plan_card, route, skipped_by_label

with open("boards.yml") as f:
    CFG = yaml.safe_load(f)
DEV = next(b for b in CFG["boards"] if b["name"] == "Dev Tasks")


def pr(draft=False, status=None, archived=False, on_board=True):
    items = [{"id": "I", "isArchived": archived, "project": {"id": "P"}, "status": status and {"name": status}}]
    return {"__typename": "PullRequest", "isDraft": draft, "projectItems": {"nodes": items if on_board else []}}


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
        self.assertEqual(plan_card(pr(draft=True, on_board=False), DEV, "P"), (True, "In progress"))
        self.assertEqual(plan_card(pr(on_board=False), DEV, "P"), (True, "In review"))
        issue = {"__typename": "Issue", "projectItems": {"nodes": []}}
        self.assertEqual(plan_card(issue, DEV, "P"), (True, None))

    def test_moves_only_from_allowed_statuses(self):
        self.assertEqual(plan_card(pr(status="🗂️ Backlog"), DEV, "P"), (False, "In review"))
        self.assertEqual(plan_card(pr(status="👨🏻‍💻 In progress"), DEV, "P"), (False, "In review"))
        self.assertEqual(plan_card(pr(status=None), DEV, "P"), (False, "In review"))
        self.assertEqual(plan_card(pr(status="⛔️ Blocked"), DEV, "P"), (False, None))
        self.assertEqual(plan_card(pr(status="✅ Done"), DEV, "P"), (False, None))
        self.assertEqual(plan_card(pr(draft=True, status="👀 In review"), DEV, "P"), (False, None))  # never backwards

    def test_leaves_archived_and_correct_cards_alone(self):
        self.assertEqual(plan_card(pr(archived=True), DEV, "P"), (False, None))
        self.assertEqual(plan_card(pr(status="👀 In review"), DEV, "P"), (False, None))

    def test_add_only_board_never_moves(self):
        self.assertEqual(plan_card(pr(status="🗂️ Backlog"), dict(DEV, mode="add"), "P"), (False, None))


if __name__ == "__main__":
    unittest.main()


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
