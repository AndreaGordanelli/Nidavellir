"""RE-04 (ADR-0025): one read-only code workspace for any language."""
import os
import subprocess
import uuid

import pytest
from sqlalchemy.orm import Session

import code_workspace
import projection
from database import Database
from tests.research_support import active_arena, bind, client, contract

# language: (file, line that holds the sink, first version, fixed version)
TARGETS = {
    "java": ("src/main/java/org/acme/ItemStore.java", 3,
             "package org.acme;\nclass ItemStore {\n  void delete(int id) { db.run(id); }\n}\n",
             "package org.acme;\nclass ItemStore {\n  void delete(int id) { own(id); db.run(id); }\n}\n"),
    "go": ("store/item.go", 3,
           "package store\n\nfunc Delete(id int) { db.run(id) }\n",
           "package store\n\nfunc Delete(id int) { own(id); db.run(id) }\n"),
    "python": ("app/items.py", 2,
               "def delete(id):\n    db.run(id)\n",
               "def delete(id):\n    own(id); db.run(id)\n")}


def _git(repo, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "Dev", "GIT_AUTHOR_EMAIL": "dev@example.invalid",
           "GIT_COMMITTER_NAME": "Dev", "GIT_COMMITTER_EMAIL": "dev@example.invalid"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, env=env,
                          capture_output=True, text=True).stdout.strip()


def _commit(repo, message, files):
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(text if isinstance(text, bytes) else text.encode())
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture()
def sources(tmp_path, monkeypatch):
    root = tmp_path / "sources"
    root.mkdir()
    monkeypatch.setenv("RESEARCH_SOURCES_DIR", str(root))
    monkeypatch.delenv("RESEARCH_REPO_DIR", raising=False)

    def make(name, files, message="first"):
        (root / name).mkdir()
        _git(root / name, "init", "-q")
        return root / name, _commit(root / name, message, files)
    make.root = root
    return make


@pytest.fixture()
def lab():
    operator, agent = client("operator"), client("agent")
    arena = active_arena()
    bind(operator, arena, agent, "attacker")
    campaign = operator.post("/research/campaigns", json={
        "name": uuid.uuid4().hex, "product": "p"}).json()["campaign_id"]
    operator.post(f"/research/campaigns/{campaign}/arenas", json={"arena_id": arena})
    return operator, agent, arena, campaign


def _pin(operator, campaign, checkout, ref="HEAD", name="app", **fields):
    return operator.post(f"/research/campaigns/{campaign}/sources", json={
        "name": name, "checkout": checkout, "ref": ref, **fields})


def _ask(who, arena, op, status=200, **body):
    r = who.post(f"/arenas/{arena}/code/{op}", json=body)
    assert r.status_code == status, r.text
    return r.json()


@pytest.mark.parametrize("language", TARGETS)
def test_the_same_workflow_on_every_language(sources, lab, language):
    """Acceptance: search, read, history and compare, with no language-specific step."""
    operator, agent, arena, campaign = lab
    path, line, before, after = TARGETS[language]
    repo, old = sources(language, {path: before, "docs/readme.txt": "delete things\n"})
    new = _commit(repo, "check the owner", {path: after})
    assert _pin(operator, campaign, language, old).status_code == 201
    hypothesis = agent.post(f"/arenas/{arena}/hypotheses", json=contract()).json()["id"]

    found = _ask(agent, arena, "search", query="db.run(", hypothesis_id=hypothesis)
    assert [(m["path"], m["line"]) for m in found["matches"]] == [(path, line)]
    by_expression = _ask(agent, arena, "search", query="DELETE *\\(", regex=True, ignore_case=True,
                         paths=[path.split("/")[0]])
    assert by_expression["total"] == 1
    text = _ask(agent, arena, "read", path=path, start=line, lines=1, hypothesis_id=hypothesis)
    assert "db.run(id)" in text["text"] and text["commit"] == old and text["pinned"]
    assert [c["subject"] for c in _ask(agent, arena, "history", path=path, ref=new)["commits"]] \
        == ["check the owner", "first"]
    changed = _ask(agent, arena, "compare", from_ref=old, to_ref=new)
    assert [(f["path"], f["change"]) for f in changed["files"]] == [(path, "changed")]
    assert "own(id)" in _ask(agent, arena, "compare", from_ref=old, to_ref=new, path=path)["patch"]

    # The human has the same tools, and both land on one record and one map.
    human = operator.post(f"/research/campaigns/{campaign}/code/read", json={"path": path}).json()
    assert human["blob"] == text["blob"]
    steps = operator.get(f"/research/campaigns/{campaign}/steps",
                         params={"tool": "code"}).json()["steps"]
    assert {s["actor_kind"] for s in steps} == {"agent", "human"}
    assert {s["hypothesis_id"] for s in steps if s["actor_kind"] == "agent"} == {hypothesis, None}
    source = operator.get(f"/research/campaigns/{campaign}/sources").json()["sources"][0]
    assert (source["opened"], source["changed_since"], source["files"]) == (1, 0, 2)
    assert source["readers"] == {"agent": 1, "human": 1}
    # The fix moves the pin: what was read is now an older version.
    moved = _pin(operator, campaign, language, new).json()["sources"][0]
    assert (moved["commit"], moved["opened"], moved["changed_since"]) == (new, 1, 1)
    assert _git(repo, "status", "--porcelain") == ""


def test_nothing_outside_the_checkout_is_reached(sources, lab, tmp_path):
    operator, agent, arena, campaign = lab
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET\n")
    repo, _ = sources("app", {"a.txt": "x\n"})
    (repo / "link.txt").symlink_to(secret)
    (repo / "dir").symlink_to(tmp_path)
    _commit(repo, "links", {})
    (repo / "untracked.txt").write_text("TOPSECRET\n")
    assert _pin(operator, campaign, "app").status_code == 201
    for path in ("link.txt", "dir/secret.txt", "../secret.txt", "a/../../secret.txt",
                 str(secret), ":(top)a.txt", "untracked.txt", ".git/config"):
        assert "TOPSECRET" not in str(_ask(agent, arena, "read", 422, path=path))
    assert _ask(agent, arena, "search", query="TOPSECRET")["matches"] == []
    for ref in ("--output=x", "HEAD:a.txt", "../x"):
        _ask(agent, arena, "read", 422, path="a.txt", ref=ref)
    # A word git would treat as an option or a transport is only text to look for.
    assert _ask(agent, arena, "search", query="--open-files-in-pager=id fetch")["matches"] == []

    root = sources.root
    (root / "linked").symlink_to(repo)
    _git(repo, "worktree", "add", "-q", str(root / "worktree"))
    _git(root, "clone", "-q", "--shared", str(repo), str(root / "borrowed"))
    (root / "plain").mkdir()
    listed = {c["name"]: c["problem"] for c in operator.get("/research/checkouts").json()["checkouts"]}
    assert listed.pop("app") is None
    assert set(listed) == {"linked", "worktree", "borrowed", "plain"} and all(listed.values())
    for name in (*listed, "..", "../app"):
        assert _pin(operator, campaign, name).status_code == 422, name


def test_only_the_campaigns_researchers_read_its_source(sources, lab):
    operator, agent, arena, campaign = lab
    sources("app", {"a.txt": "x\n"})
    assert "no source is pinned" in str(_ask(agent, arena, "read", 422))
    _pin(operator, campaign, "app")
    outsider, watcher = client("agent"), client("agent")
    bind(operator, arena, watcher, "defender")
    _ask(outsider, arena, "read", 403)
    _ask(watcher, arena, "read", 403)
    lone = active_arena()
    bind(operator, lone, outsider, "attacker")
    assert _ask(outsider, lone, "read", 409)["detail"]["code"] == "no_campaign"
    assert agent.post(f"/research/campaigns/{campaign}/code/read", json={}).status_code == 403
    assert agent.get("/research/checkouts").status_code == 403
    assert _pin(agent, campaign, "app").status_code == 403
    _ask(agent, arena, "read", 404, hypothesis_id="H-none")
    operator.post(f"/arenas/{arena}/bindings/{agent.name}/pause")
    _ask(agent, arena, "read", 423)


def test_odd_files_pages_and_several_sources(sources, lab):
    operator, agent, arena, campaign = lab
    repo, _ = sources("app", {
        "latin.c": b"// caf\xe9\nint x;\n", "image.bin": b"\0\1\2", "empty": "",
        "a:b.txt": "needle\n", "many.txt": "needle\n" * 120, "long.txt": "n" * 9000,
        **{f"lib/m{i}/f{j}.go": "package m\n" for i in range(3) for j in range(4)}})
    _pin(operator, campaign, "app")
    assert _ask(agent, arena, "read", path="latin.c")["text"] == "// caf\ufffd\nint x;"
    assert "binary" in str(_ask(agent, arena, "read", 422, path="image.bin"))
    assert _ask(agent, arena, "read", path="empty")["total_lines"] == 0
    assert len(_ask(agent, arena, "read", path="long.txt")["text"]) < 2100
    page = _ask(agent, arena, "read", path="many.txt", start=101, lines=10)
    assert (page["start"], page["end"], page["next_start"]) == (101, 110, 111)
    _ask(agent, arena, "read", 422, path="many.txt", start=500)
    seen, offset = [], 0
    while offset is not None:
        found = _ask(agent, arena, "search", query="needle", offset=offset)
        seen, offset = seen + found["matches"], found["next_offset"]
    assert len(seen) == found["total"] == 121 and seen[0]["path"] == "a:b.txt"
    assert "Unmatched (" in str(_ask(agent, arena, "search", 422, query="(", regex=True))
    top = _ask(agent, arena, "read")
    assert {"name": "lib", "kind": "directory"} in top["entries"]
    under = agent.get(f"/arenas/{arena}/code/sources", params={"under": "lib"}).json()
    assert [(a["area"], a["files"]) for a in under["sources"][0]["areas"]] == [
        ("lib/m0/", 4), ("lib/m1/", 4), ("lib/m2/", 4)]
    _pin(operator, campaign, "app", name="other")
    assert "name one: app, other" in str(_ask(agent, arena, "read", 422))
    assert _ask(agent, arena, "read", source="other")["source"] == "other"
    left = operator.post(f"/research/campaigns/{campaign}/sources/other/unpin").json()
    assert [s["name"] for s in left["sources"]] == ["app"]


def test_search_survives_a_line_feed_in_a_file_name(sources, lab):
    operator, agent, arena, campaign = lab
    sources("app", {"a.txt": "needle\n", "odd\nname.txt": "x\nneedle: 2\n", "z.txt": "needle\n"})
    _pin(operator, campaign, "app")
    found = _ask(agent, arena, "search", query="needle")
    assert found["total"] == 3
    assert [(m["path"], m["line"], m["text"]) for m in found["matches"]] == [
        ("a.txt", 1, "needle"), ("odd\nname.txt", 2, "needle: 2"), ("z.txt", 1, "needle")]


def test_a_match_cut_short_is_dropped():
    whole = b"c:a\nb\x001\x00text\n"
    for cut in range(len(whole)):
        assert code_workspace._grep_lines(whole + whole[:cut]) == [(b"c:a\nb", b"1", b"text")]


def test_the_rule_pack_is_optional(sources, lab):
    operator, agent, arena, campaign = lab
    sources("app", {"views.py": "class V:\n    permission_classes = (IsAuthenticated,)\n"})
    _pin(operator, campaign, "app")
    assert "no rule pack" in str(_ask(agent, arena, "search", 422, rule="bare-auth-view"))
    _pin(operator, campaign, "app", rule_pack="django")
    site = _ask(agent, arena, "search", rule="bare-auth-view")["matches"][0]
    assert (site["path"], site["line"], site["status"]) == ("views.py", 2, "manual-review")
    assert _pin(operator, campaign, "app", rule_pack="rails").status_code == 422


def test_pins_and_map_can_be_rebuilt(sources, lab):
    operator, agent, arena, campaign = lab
    repo, _ = sources("app", {"a.txt": "x\n" * 30})
    _pin(operator, campaign, "app")
    for start in (1, 11, 25):
        _ask(agent, arena, "read", path="a.txt", start=start, lines=10)
    with Session(Database()._engine) as session:
        row = session.get(projection.CodeFile, (campaign, "app", "a.txt"))
        assert row.ranges == "[[1, 20], [25, 30]]"
        before = projection.digest(session)
        projection.rebuild(session)
        assert projection.digest(session) == before


def test_the_gateway_numbers_the_lines():
    from gateway import tools
    from gateway.session import Session as AgentSession
    from gateway.stances import Stance

    class Client:
        @staticmethod
        def code_lookup(_key, arena, op, body):
            assert (arena, op, body) == ("a", "read", {"path": "x.go", "start": 9})
            return {"start": 9, "end": 10, "text": "one\ntwo"}

    ctx = tools.GatewayContext(client=Client(), session=AgentSession("k", Stance.attacker))
    out = tools.code_lookup(ctx, "a", "read", path="x.go", start=9, source=None)
    assert out["text"] == "     9  one\n    10  two"
    ctx.session = AgentSession("k", Stance.defender)
    with pytest.raises(tools.ToolNotAllowed):
        tools.code_lookup(ctx, "a", "read", path="x.go")
