"""Candidate asks in a long request (#18134): a short ask buried in a long, chatty request must be found."""
import unittest

from agi import asks

# Synthetic, in the shape of the request whose discussion ask was lost: a long message, several asks, one of them a
# short sentence between longer ones.
LONG_REQUEST = (
    "the layer list looks odd when it gets long and i keep losing track of which group is which, it is kind of "
    "confusing. please make the layer list clearer. also make the brushes better and add a few brush presets "
    "or something i can pick from, like five or so, whatever works. hold a discussion about all of this. "
    "are the presets and the layouts stored somewhere sensible so they're not impossible to find? or can they be "
    "opened from the app somehow? and the option to choose where quick saves go, instead of the save dialog every "
    "single time i just want to save a copy quickly.")


class AsksTest(unittest.TestCase):
    def test_finds_the_short_ask_between_long_ones(self):
        found = asks.candidates(LONG_REQUEST)
        self.assertIn("hold a discussion about all of this.", found)
        self.assertIn("please make the layer list clearer.", found)
        self.assertTrue(any("brush presets" in sentence for sentence in found))

    def test_skips_short_messages_filler_and_repeats(self):
        self.assertEqual(asks.candidates("please fix the brush"), [])
        text = "please fix it. " * 40 + "yk. idk."
        self.assertEqual(asks.candidates(text), ["please fix it."])

    def test_excludes_quoted_and_fenced_examples_without_losing_inline_code(self):
        text = ("> please delete this file.\n" * 20 +
                "~~~~sh\nplease run this command.\n~~~\nplease keep ignoring this.\n~~~~\n"
                "```\nplease ignore me.\n```\nplease check `config.json`.")
        self.assertEqual(asks.candidates(text), ["please check `config.json`."])

    def test_caps_the_list(self):
        text = " ".join(f"please fix thing number {n}." for n in range(60))
        self.assertEqual(len(asks.candidates(text)), asks.CAP)


if __name__ == "__main__":
    unittest.main()
