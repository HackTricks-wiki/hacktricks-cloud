import unittest
from translation_quality import markdown_problems


class PublishedBookmarkPrefixTests(unittest.TestCase):
    def test_leading_published_aliases_do_not_move_reader_markup(self):
        source = '# Guide\n\nRead **the [guide](page.md)** and use `tool`.\n'
        prefix = ('<span class="translation-source-anchor" id="old-one"></span>\n'
                  '<span class="translation-source-anchor" id="old-two"></span>\n\n')
        self.assertEqual(markdown_problems(source, prefix + source, allow_source_aliases=True), [])
        self.assertNotEqual(markdown_problems(source, prefix + source), [])

    def test_prefix_does_not_hide_changed_links_emphasis_or_code(self):
        source = '# Guide\n\nRead **the [guide](page.md)** and use `tool`.\n'
        prefix = '<span class="translation-source-anchor" id="old"></span>\n\n'
        for localized in (source.replace('page.md', 'evil.example'),
                          source.replace('**', ''), source.replace('`tool`', '`different`')):
            with self.subTest(localized=localized):
                self.assertNotEqual(markdown_problems(source, prefix+localized, allow_source_aliases=True), [])

    def test_text_bearing_spans_and_code_are_not_stripped(self):
        source = '# Guide\n\nRead the [guide](page.md).\n'
        localized = '<span class="translation-source-anchor" id="old">hidden prose</span>\n\n'+source
        self.assertNotEqual(markdown_problems(source, localized, allow_source_aliases=True), [])
        original_code = '```html\n<span class="translation-source-anchor" id="old"></span>\n\n```\n'
        changed_code = original_code.replace('id="old"','id="changed"')
        self.assertNotEqual(markdown_problems(original_code, changed_code, allow_source_aliases=True), [])


if __name__ == '__main__':
    unittest.main()
