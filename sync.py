#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml>=6"]
# ///
"""Add the team's open PRs and issues to the right usegalaxy-eu project board, and set their status.

Reads boards.yml. Without --apply it only prints what it would do.
Needs GITHUB_TOKEN with read access to the repos and write access to the boards.
"""

import argparse
import datetime as dt
import fnmatch
import json
import os
import sys
import urllib.request

import yaml

API = "https://api.github.com/graphql"

SEARCH = """
query($q: String!, $after: String) {
  search(type: ISSUE, query: $q, first: 50, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      __typename
      ... on PullRequest { id url isDraft author { login } assignees(first: 10) { nodes { login } } repository { nameWithOwner } labels(first: 20) { nodes { name } } timelineItems(last: 100, itemTypes: [ADDED_TO_PROJECT_V2_EVENT]) { nodes { ... on AddedToProjectV2Event { project { id } } } } }
      ... on Issue { id url author { login } assignees(first: 10) { nodes { login } } repository { nameWithOwner } timelineItems(last: 100, itemTypes: [ADDED_TO_PROJECT_V2_EVENT]) { nodes { ... on AddedToProjectV2Event { project { id } } } } }
    }
  }
}
"""

# The board's active cards. Read from the board because an item in another org (galaxyproject) does not list
# its cards on usegalaxy-eu boards. Archived cards are not listed here at all; see plan_card.
CARDS = """
query($id: ID!, $after: String) {
  node(id: $id) { ... on ProjectV2 { items(first: 100, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes { id creator { login }
            content { __typename
              ... on Issue { id url author { login } assignees(first: 10) { nodes { login } } }
              ... on PullRequest { id url author { login } assignees(first: 10) { nodes { login } } }
              ... on DraftIssue { title assignees(first: 10) { nodes { login } } } }
            status: fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
            owner: fieldValueByName(name: "Owner") { ... on ProjectV2ItemFieldSingleSelectValue { name } } } } } }
}"""

PROJECT = """
query($org: String!, $number: Int!) {
  organization(login: $org) { projectV2(number: $number) {
    id title
    field(name: "Status") { ... on ProjectV2SingleSelectField { id options { id name } } }
    owner: field(name: "Owner") { ... on ProjectV2SingleSelectField { id options { id name } } } } }
}"""

ADD = """mutation($p: ID!, $c: ID!) { addProjectV2ItemById(input: {projectId: $p, contentId: $c}) { item { id } } }"""

SET_OPTION = """mutation($p: ID!, $i: ID!, $f: ID!, $o: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $p, itemId: $i, fieldId: $f, value: {singleSelectOptionId: $o}}) { projectV2Item { id } }
}"""


def gql(query, tolerate=False, **variables):
    req = urllib.request.Request(
        API,
        json.dumps({"query": query, "variables": variables}).encode(),
        {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        body = json.load(r)
    if body.get("errors"):
        # Search results can point at boards in other orgs we may not read; those fields come back null.
        # Only the search tolerates that; anything else (or no data at all) is a real failure.
        if not tolerate or not body.get("data") or any(e.get("type") not in ("FORBIDDEN", "NOT_FOUND") for e in body["errors"]):
            raise RuntimeError(json.dumps(body["errors"]))
    return body["data"]


def route(repo, cfg):
    """The board a repo belongs to, or None. Skips skip_repos and the team's own personal repos."""
    repo = repo.lower()
    if repo.split("/")[0] in {p.lower() for p in cfg["people"]}:
        return None
    if repo in {r.lower() for r in cfg.get("skip_repos", [])}:
        return None
    for board in cfg["boards"]:
        if any(fnmatch.fnmatchcase(repo, pattern.lower()) for pattern in board["repos"]):
            return board
    return None


def matches(status, wanted):
    """Board option names carry emoji ("👀 In review"), config uses the plain words. "" means no status."""
    if wanted == "":
        return not status
    return bool(status) and wanted.lower() in status.lower()


def wanted_status(node, board):
    """The status a card should move to, or None to leave it alone."""
    rules = board.get("status")
    if board["mode"] != "status" or not rules or node["__typename"] != "PullRequest":
        return None
    return rules["draft_pr"] if node["isDraft"] else rules["open_pr"]


def skipped_by_label(node, board):
    """In repos listed under pr_label, only PRs with that label count (the rest is content, like social posts)."""
    label = {r.lower(): l for r, l in board.get("pr_label", {}).items()}.get(node["repository"]["nameWithOwner"].lower())
    return bool(label) and node["__typename"] == "PullRequest" and label not in {l["name"] for l in node["labels"]["nodes"]}


def plan_card(node, board, project_id, cards):
    """What to do for one PR/issue on its board: (add?, target status or None).

    cards maps content id -> active card ({"id", "status"}) on this board.
    """
    item = cards.get(node["id"])
    if item is None and any((e.get("project") or {}).get("id") == project_id for e in node["timelineItems"]["nodes"] if e):
        return False, None  # it was on this board before: someone archived or removed it on purpose
    current = (item or {}).get("status")
    target = wanted_status(node, board)
    if target is None or matches(current, target):
        return item is None, None
    if not any(matches(current, m) for m in board["status"]["may_move_from"]):
        return item is None, None  # moved by hand to Blocked, Ready, ...
    return item is None, target


def owner_of(node, people, creator=None):
    """The team member a card belongs to: the PR's author, else the first team member assigned,
    else the team member who added the card."""
    team = {p.lower(): p for p in people}
    author = ((node.get("author") or {}).get("login") or "").lower()
    if node.get("__typename") == "PullRequest" and author in team:
        return team[author]
    assigned = {a["login"].lower() for a in (node.get("assignees") or {}).get("nodes", [])}
    return next((p for p in people if p.lower() in assigned), None) or team.get((creator or "").lower())


def owner_to_set(node, board, card, people):
    """The Owner to fill in, or None. A card's Owner that is already set (by hand or before) is kept."""
    if not board.get("set_owner") or (card or {}).get("owner"):
        return None
    return owner_of(node, people, (card or {}).get("creator"))


def owner_option_id(project, board, owner):
    """The Owner option for a login, or None. A new person without an option must not stop the whole sync."""
    if not owner:
        return None
    found = next((o["id"] for o in (project.get("owner") or {}).get("options", []) if o["name"].lower() == owner.lower()), None)
    if not found:
        print(f"warning: {board['name']} has no Owner option {owner!r}, add it on the board", file=sys.stderr)
    return found


def search(query):
    after = None
    while True:
        page = gql(SEARCH, tolerate=True, q=query, after=after)["search"]
        yield from (n for n in page["nodes"] if n)
        if not page["pageInfo"]["hasNextPage"]:
            return
        after = page["pageInfo"]["endCursor"]


def load_project(ref):
    org, number = ref.split("/")
    # tolerate: a missing Status/Owner field comes back null; option_id says so if it is needed
    project = (gql(PROJECT, tolerate=True, org=org, number=int(number))["organization"] or {}).get("projectV2")
    if not project:
        sys.exit(f"{ref}: board not found")
    project["cards"], project["all_cards"], after = {}, [], None
    while True:
        page = gql(CARDS, id=project["id"], after=after)["node"]["items"]
        for i in page["nodes"]:
            card = {"id": i["id"], "status": (i["status"] or {}).get("name"), "owner": (i["owner"] or {}).get("name"),
                    "content": i["content"] or {}, "creator": (i["creator"] or {}).get("login")}
            project["all_cards"].append(card)
            if card["content"].get("id"):  # draft issues have no content id
                project["cards"][card["content"]["id"]] = card
        if not page["pageInfo"]["hasNextPage"]:
            return project
        after = page["pageInfo"]["endCursor"]


def option_id(project, name):
    if not project.get("field"):
        sys.exit(f"{project['title']}: the board has no single select field 'Status'")
    found = [o["id"] for o in project["field"]["options"] if matches(o["name"], name)]
    if len(found) != 1:
        sys.exit(f"{project['title']}: Status {name!r} matches {len(found)} options, need exactly 1")
    return found[0]


def main():
    ap = argparse.ArgumentParser(description="Sync the team's open PRs and issues to the usegalaxy-eu project boards.")
    ap.add_argument("--config", default=os.path.join(os.path.dirname(__file__), "boards.yml"))
    ap.add_argument("--apply", action="store_true", help="make the changes (default: only print them)")
    args = ap.parse_args()
    with open(args.config) as f:
        cfg = yaml.safe_load(f)
    for board in cfg["boards"]:
        if board["mode"] not in ("off", "add", "status"):  # unquoted `off` in YAML reads as false
            sys.exit(f"{board['name']}: mode must be \"off\", \"add\" or \"status\", got {board['mode']!r}")

    since = (dt.date.today() - dt.timedelta(days=cfg["max_age_days"])).isoformat()
    nodes = {}
    for person in cfg["people"]:
        for q in (f"is:pr author:{person}", f"assignee:{person}"):
            for n in search(f"{q} is:open archived:false updated:>={since}"):
                nodes[n["id"]] = n

    projects, lines = {}, []
    for node in sorted(nodes.values(), key=lambda n: n["url"]):
        board = route(node["repository"]["nameWithOwner"], cfg)
        if not board or board["mode"] == "off" or skipped_by_label(node, board):
            continue
        if board["project"] not in projects:
            projects[board["project"]] = load_project(board["project"])
        project = projects[board["project"]]
        add, target = plan_card(node, board, project["id"], project["cards"])
        if not add and not target:
            continue
        option = option_id(project, target) if target else None  # checked in dry runs too
        owner = owner_to_set(node, board, None, cfg["people"]) if add else None  # existing cards: see below
        owner_option = owner_option_id(project, board, owner)
        lines.append(f"- {'add' if add else 'move'} {node['url']} on {board['name']}" + (f" -> {target}" if target else "")
                     + (f" (owner {owner})" if owner_option else ""))
        if not args.apply:
            continue
        if add:
            item_id = gql(ADD, p=project["id"], c=node["id"])["addProjectV2ItemById"]["item"]["id"]
        else:
            item_id = project["cards"][node["id"]]["id"]
        if target:
            gql(SET_OPTION, p=project["id"], i=item_id, f=project["field"]["id"], o=option)
        if owner_option:
            gql(SET_OPTION, p=project["id"], i=item_id, f=project["owner"]["id"], o=owner_option)

    # Owner for every card already on the board, also ones the search above doesn't cover
    # (older items, skipped repos, draft cards, cards added by hand).
    for board in cfg["boards"]:
        if not board.get("set_owner") or board["mode"] == "off":
            continue
        if board["project"] not in projects:
            projects[board["project"]] = load_project(board["project"])
        project = projects[board["project"]]
        for card in project["all_cards"]:
            owner = owner_to_set(card["content"], board, card, cfg["people"])
            owner_option = owner_option_id(project, board, owner)
            if not owner_option:
                continue
            name = card["content"].get("url") or f"draft card {card['content'].get('title')!r}"
            lines.append(f"- set owner of {name} on {board['name']} (owner {owner})")
            if args.apply:
                gql(SET_OPTION, p=project["id"], i=card["id"], f=project["owner"]["id"], o=owner_option)

    head = f"{'Changed' if args.apply else 'Dry run, would change'}: {len(lines)} cards ({len(nodes)} open items checked, updated since {since})"
    report = "\n".join([head, *lines])
    print(report)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
