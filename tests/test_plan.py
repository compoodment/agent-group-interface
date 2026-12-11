"""The generated plan view (#18067, #18134): pure functions over to-do rows, no store and no live data."""
import unittest

from agi import plan


def row(id, *, source=None, owner="claude", actor="claude", wait=None, due=None, done=False, project="Artlab",
        title="", open_items=(), is_next=False):
    return {"id": id, "source_id": source, "owner": owner, "next_actor": actor, "wait_for": wait, "due_at": due,
            "result": "done" if done else None, "project": project, "title": title, "open_items": list(open_items),
            "is_next": is_next}


class PlanTest(unittest.TestCase):
    def test_groups_by_request_and_nests_waiting_work_under_what_it_waits_for(self):
        rows = [row(10, source=5, title="build"), row(11, source=5, wait="todo:10", actor=None, title="check"),
                row(12, source=7, actor="user", title="ask"), row(13, title="loose")]
        groups = plan.build(rows, now=0)
        self.assertEqual([source for source, _ in groups], [5, 7, None])
        first = groups[0][1]
        self.assertEqual([node["item"]["id"] for node in first], [10])
        self.assertEqual([child["item"]["id"] for child in first[0]["children"]], [11])
        self.assertEqual(first[0]["children"][0]["state"], "waits on todo:10")
        self.assertEqual(groups[1][1][0]["state"], "you")

    def test_a_wait_on_a_closed_to_do_stays_under_its_own_request(self):
        rows = [row(10, source=5, done=True), row(11, source=6, wait="todo:10")]
        self.assertEqual([(source, [n["item"]["id"] for n in nodes]) for source, nodes in plan.build(rows, now=0)],
                         [(6, [11])])

    def test_due_pinned_next_held_and_project_filter(self):
        rows = [row(1, due=100, actor="codex"), row(2, actor=None), row(3, actor=None, is_next=True),
                row(4, actor="claude"), row(5, actor=None, project="AGI")]
        states = {node["item"]["id"]: node["state"]
                  for _, nodes in plan.build(rows, now=50, held={4: "release freeze"}) for node in nodes}
        self.assertTrue(states[1].startswith("due "))
        self.assertEqual(states[2], "no next actor")
        self.assertEqual(states[3], "claude (Next)")
        self.assertEqual(states[4], "held: release freeze")
        self.assertEqual([node["item"]["id"] for _, nodes in plan.build(rows, project="AGI", now=50) for node in nodes], [5])
        self.assertFalse(hasattr(plan, "parked"), "the parked rule lives in store.lint_todos only")

    def test_render_shows_requests_indentation_owner_state_and_open_items(self):
        rows = [row(10, source=5, title="build it", open_items=["T10.1", "T10.2"]),
                row(11, source=5, wait="todo:10", owner="codex", actor=None, title="check it")]
        text = plan.render(plan.build(rows, now=0), title_of=lambda source: "please\nbuild the thing")
        self.assertEqual(text.splitlines(), [
            "#5  please build the thing",
            "  T10 claude [claude] · 2 open items  build it",
            "    T11 codex [waits on todo:10]  check it",
        ])
        self.assertEqual(plan.render([]), "Nothing open.\n")


if __name__ == "__main__":
    unittest.main()
