import unittest

from segment_translator import plan_page, validate_segment
from translation_backlog import chapter_validation_problems
from translation_quality import unexpected_reader_script


class ReaderScriptTests(unittest.TestCase):
    def test_short_foreign_headings_are_rejected_before_cache_or_publication(self):
        source = "## Tools and platforms for AI models\n"
        for heading in ("AI მოდელების ინსტრუმენტები და პლატფორმები",
                        "Inference-ի աշխատող պրոցեսների մեկուսացում LSM-ով"):
            with self.subTest(heading=heading):
                localized = "## " + heading + "\n"
                self.assertTrue(unexpected_reader_script(source, localized, "it"))
                segment = plan_page(source).segments[0]
                self.assertEqual(validate_segment(segment, heading, "it"), (False, "wrong language"))
                self.assertIn("untranslated or wrong-language reader text",
                              chapter_validation_problems(source, localized, "it"))

    def test_technical_english_remains_allowed(self):
        source = "## Rootless containers and Unix sockets\n"
        localized = "## Container rootless e socket Unix\n"
        self.assertFalse(unexpected_reader_script(source, localized, "it"))
        self.assertNotIn("untranslated or wrong-language reader text",
                         chapter_validation_problems(source, localized, "it"))

    def test_code_identifiers_quotes_and_existing_source_examples_remain_allowed(self):
        foreign = "მოდელების ინსტრუმენტები და პლატფორმები"
        for source, localized in (
            (f"Example: {foreign}\n", f"Esempio: {foreign}\n"),
            ("Run the command.\n", f"Esegui `{foreign}`.\n"),
            ("Example:\n", f"Esempio:\n\n```text\n{foreign}\n```\n"),
            ("Quoted example:\n", f"Esempio citato:\n\n> {foreign}\n"),
            ("Product name\n", "Prodotto: საქართველომოდელი\n"),
        ):
            with self.subTest(localized=localized):
                self.assertFalse(unexpected_reader_script(source, localized, "it"))

    def test_unconfigured_language_is_not_assumed(self):
        self.assertFalse(unexpected_reader_script("Tools", "მოდელების ინსტრუმენტები", "ka"))


if __name__ == "__main__":
    unittest.main()
