"""Normalisation, similarity and the duplicate rule: the one place that compares task texts."""
import unittest

from merlin_desk.similar import contains_phrase, is_duplicate, normalise, similarity, words

DUPLICATES = [
    ("Brille abholen", "brille abholen!"),
    ("Brille abholen", "Brille beim Optiker abholen"),
    ("Müller anrufen", "Mueller anrufen"),
    ("Steuer", "steuer!"),
]
DIFFERENT = [
    ("Brille abholen", "Brille putzen"),
    ("Mama anrufen", "Papa anrufen"),
    ("Paket abholen", "Brille abholen"),
    ("Steuer", "Steuer machen"),
    ("Auto", "Auto waschen"),
    ("Brille abholen", "Brille abholen Auto waschen"),
]


class SimilarTests(unittest.TestCase):
    def test_normalise(self):
        self.assertEqual(normalise("Müller-Straße!"), "mueller strasse")
        self.assertEqual(normalise("  ÄÖÜ  café\n"), "aeoeue cafe")
        self.assertEqual(normalise("?!"), "")

    def test_words_drop_stop_words_unless_nothing_else_is_left(self):
        self.assertEqual(words("Die Brille beim Optiker"), {"brille", "optiker"})
        self.assertEqual(words("die das"), {"die", "das"})

    def test_duplicates_both_ways(self):
        for a, b in DUPLICATES:
            with self.subTest(a=a, b=b):
                self.assertTrue(is_duplicate(a, b))
                self.assertTrue(is_duplicate(b, a))

    def test_not_duplicates_both_ways(self):
        for a, b in DIFFERENT:
            with self.subTest(a=a, b=b):
                self.assertFalse(is_duplicate(a, b))
                self.assertFalse(is_duplicate(b, a))

    def test_similarity_is_symmetric_and_bounded(self):
        for a, b in DUPLICATES + DIFFERENT:
            with self.subTest(a=a, b=b):
                self.assertEqual(similarity(a, b), similarity(b, a))
                self.assertTrue(0 <= similarity(a, b) <= 1)
        self.assertEqual(similarity("Brille abholen", "brille abholen!"), 1)
        self.assertEqual(similarity("Brille abholen", "Paket putzen"), 0)

    def test_empty_text(self):
        self.assertEqual(similarity("", "Brille"), 0)
        self.assertFalse(is_duplicate("", ""))
        self.assertFalse(is_duplicate("!!", "Brille"))

    def test_done_words_do_not_change_a_query(self):
        long = similarity("Hab die Brille schon abgeholt", "Brille abholen")
        self.assertEqual(long, similarity("Brille ist abgeholt", "Brille abholen"))
        self.assertGreater(long, 0)
        self.assertGreater(similarity("Brillen", "Brille abholen"), 0)  # prefix of at least four letters

    def test_contains_phrase_matches_whole_words(self):
        self.assertTrue(contains_phrase("Kunde Meier", "Angebot für kunde meier schicken"))
        self.assertTrue(contains_phrase("Müller", "Mueller anrufen"))
        self.assertFalse(contains_phrase("Meier", "Meierhof besuchen"))
        self.assertFalse(contains_phrase("", "irgendwas"))


if __name__ == "__main__":
    unittest.main()
