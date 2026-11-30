"""What every model call sends, what it is charged as, and when it is refused.

Haiku 5.5 thinks unless told not to, and thinking spends max_tokens. The crop
check has the smallest cap, and a cut-off answer there keeps the crop with
nothing on screen looking wrong, so only the request itself can be checked.
"""

import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import ai

# Each way into the model: the call, an answer it accepts, and its output cap.
ROUTES = {
    "text": (lambda: ai.structure_recipe("2 eggs"), {"tags": []}, 4600),
    "image": (lambda: ai.structure_recipe_image("eA==", "image/jpeg"), {"tags": []}, 4600),
    "pick": (lambda: ai.pick_food_crop("eA==", "image/jpeg"), {"verdict": "none"}, 800),
    "check": (lambda: ai.crop_shows_food("eA==", "image/jpeg"), {"shows_food": False}, 60),
    "frame": (lambda: ai.pick_frame("eA==", "image/jpeg"), {"frame": 0}, 80),
}


def reply(answer, stop_reason="end_turn"):
    # Different counts, so swapped prices give a different total: 1.0 + 0.5 cents.
    return SimpleNamespace(
        usage=SimpleNamespace(input_tokens=100_000, output_tokens=10_000),
        stop_reason=stop_reason,
        content=[SimpleNamespace(type="text", text=json.dumps(answer))],
    )


class ModelCall(unittest.TestCase):
    def _run(self, call, response, *, spent=0, error=None):
        """(result, messages.create, record_usage), the last two as mocks."""
        result = None
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test"}), patch.object(
            ai, "MONTHLY_BUDGET_CENTS", 500
        ), patch("app.usage.month_spend_cents", return_value=spent), patch(
            "app.usage.record_usage"
        ) as record, patch("anthropic.Anthropic") as client:
            create = client.return_value.messages.create
            create.return_value = response
            if error:
                with self.assertRaises(error):
                    call()
            else:
                result = call()
        return result, create, record

    def assert_recorded(self, record):
        record.assert_called_once()
        cents, model = record.call_args.args
        self.assertAlmostEqual(cents, 1.5)
        self.assertEqual(model, "claude-haiku-5-5")

    def test_every_route_sends_haiku_5_5_with_thinking_off_and_its_own_cap(self):
        for name, (call, answer, cap) in ROUTES.items():
            with self.subTest(name):
                _, create, _ = self._run(call, reply(answer))
                create.assert_called_once()
                sent = create.call_args.kwargs
                self.assertEqual(sent["model"], "claude-haiku-5-5")
                self.assertEqual(sent["thinking"], {"type": "disabled"})
                self.assertEqual(sent["max_tokens"], cap)
                # Each of these is a 400 on Haiku 5.5.
                for gone in ("temperature", "top_p", "top_k"):
                    self.assertNotIn(gone, sent)
                self.assertEqual(sent["messages"][-1]["role"], "user")

    def test_a_call_is_recorded_at_haiku_5_5_prices(self):
        call, answer, _ = ROUTES["check"]
        _, _, record = self._run(call, reply(answer))
        self.assert_recorded(record)

    def test_the_crop_check_passes_on_a_plain_no(self):
        call, answer, _ = ROUTES["check"]
        result, _, _ = self._run(call, reply(answer))
        self.assertIs(result, False)

    def test_a_refusal_or_a_cut_off_answer_is_an_error_and_still_paid_for(self):
        call, answer, _ = ROUTES["check"]
        for stop in ("refusal", "max_tokens"):
            with self.subTest(stop):
                _, _, record = self._run(call, reply(answer, stop), error=ai.AIError)
                self.assert_recorded(record)

    def test_a_spent_budget_makes_no_call(self):
        call, answer, _ = ROUTES["check"]
        for spent in (500, 500.01):
            with self.subTest(spent):
                _, create, record = self._run(call, reply(answer), spent=spent, error=ai.AIBudgetError)
                create.assert_not_called()
                record.assert_not_called()

    def test_under_budget_or_untracked_still_calls(self):
        call, answer, _ = ROUTES["check"]
        for spent in (499.99, None):
            with self.subTest(spent):
                _, create, _ = self._run(call, reply(answer), spent=spent)
                create.assert_called_once()


if __name__ == "__main__":
    unittest.main()
