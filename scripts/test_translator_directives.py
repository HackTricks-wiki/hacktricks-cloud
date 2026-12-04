import unittest

from translator import (
    preserve_mdbook_directives, preserve_reference_markup,
    protected_markup_is_intact, protected_markup_spans, REFERENCE_LINE_RE,
)
from translation_quality import markdown_problems


class PreserveMdbookDirectivesTests(unittest.TestCase):
    def test_reordered_tab_selectors_are_not_reassigned_to_the_wrong_content(self):
        source = ('{{#tabs }}\n{{#tab name="First" }}\nFirst example.\n{{#endtab }}\n'
                  '{{#tab name="Second" }}\nSecond example.\n{{#endtab }}\n{{#endtabs }}\n')
        reordered = (source.replace('name="First"', 'name="Second"', 1)
                     .replace('name="Second" }}\nSecond example.', 'name="First" }}\nDeuxième exemple.'))
        self.assertEqual(preserve_mdbook_directives(source, reordered), source)

    def test_prose_can_wrap_but_must_stay_inside_its_tab(self):
        source = ('{{#tabs }}\n{{#tab name="Guide" }}\nRead the guide, then check the schedule.\n'
                  '{{#endtab }}\n{{#endtabs }}\n')
        localized = source.replace('Read the guide, then check the schedule.',
                                   'Lisez le guide,\npuis vérifiez les horaires.')
        moved = localized.replace('Lisez le guide,\npuis vérifiez les horaires.\n{{#endtab }}',
                                  '{{#endtab }}\nLisez le guide,\npuis vérifiez les horaires.')
        self.assertEqual(markdown_problems(source, localized), [])
        self.assertEqual(markdown_problems(source, moved), ['changed mdBook tab boundaries or selectors'])
        literal = f'\n```text\n{source}```\n'
        self.assertEqual(markdown_problems(source + literal, localized + literal), [])

    def test_restores_translated_directive_and_attribute_names(self):
        source = '''{{#tabs }}
{{#tab name="API" }}
Use the API.
{{#endtab }}
{{#endtabs }}'''
        translated = '''{{#oortjies }}
{{#oortjie naam="API" }}
Gebruik die API.
{{#eindoortjie }}
{{#eindoortjies }}'''

        self.assertEqual(
            preserve_mdbook_directives(source, translated),
            '''{{#tabs }}
{{#tab name="API" }}
Gebruik die API.
{{#endtab }}
{{#endtabs }}''',
        )

    def test_restores_attribute_when_directive_name_was_preserved(self):
        source = '{{#tab name="API" }}\nUse the API.\n{{#endtab }}'
        translated = '{{#tab naam="API" }}\nGebruik die API.\n{{#endtab }}'

        self.assertEqual(
            preserve_mdbook_directives(source, translated),
            '{{#tab name="API" }}\nGebruik die API.\n{{#endtab }}',
        )

    def test_falls_back_to_source_when_directive_count_changes(self):
        source = '{{#tabs }}\n{{#endtabs }}'
        translated = '{{#tabs }}\nVertaalde teks'

        self.assertEqual(preserve_mdbook_directives(source, translated), source)

    def test_leaves_plain_translation_unchanged(self):
        self.assertEqual(
            preserve_mdbook_directives('Original prose', 'Translated prose'),
            'Translated prose',
        )


class PreserveReferenceMarkupTests(unittest.TestCase):
    def test_document_structure_accepts_a_localized_references_heading(self):
        source = "## References\n\n- [1] [Source](https://example.com/source)\n"
        localized = "## 参考資料\n\n- [1] [出典](https://example.com/source)\n"

        self.assertTrue(protected_markup_is_intact(source, localized))
        self.assertFalse(protected_markup_is_intact(source, localized.replace("## 参考資料\n", "")))

    def test_reference_prose_after_url_remains_translatable(self):
        source = ('## References\n\n- [2] [chmod man page]'
                  '(https://keith.github.io/xcode-man-pages/chmod.1.html) '
                  '(directory search/execute bit)\n')
        localized = ('## References\n\n- [2] [chmod kılavuzu]'
                     '(https://keith.github.io/xcode-man-pages/chmod.1.html) '
                     '(dizin arama/çalıştırma biti)\n')
        self.assertTrue(protected_markup_is_intact(source, localized))
        self.assertEqual(preserve_reference_markup(source, localized), localized)
        protected = ''.join(source[start:end] for start, end in protected_markup_spans(source))
        self.assertNotIn('directory search', protected)

    def test_reference_url_parentheses_and_suffix_are_separate(self):
        source = '- [3] [T](https://en.wikipedia.org/wiki/X_(y)) - explanatory note\n'
        localized = '- [3] [Başlık](https://en.wikipedia.org/wiki/X_(y)) - açıklayıcı not\n'
        match = REFERENCE_LINE_RE.search(source)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(3), 'https://en.wikipedia.org/wiki/X_(y)')
        self.assertEqual(match.group(4), ' - explanatory note')
        self.assertTrue(protected_markup_is_intact(source, localized))
        self.assertEqual(preserve_reference_markup(source, localized), localized)
        protected = ''.join(source[start:end] for start, end in protected_markup_spans(source))
        self.assertNotIn('explanatory note', protected)
        self.assertIsNone(REFERENCE_LINE_RE.search('- [3] ordinary prose after a number\n'))

    def test_restores_cross_chapter_citation_destination(self):
        citation = '<sup>[[8]](../../aws-privilege-escalation/aws-eks-privesc/README.md#references)</sup>'
        source = 'The public endpoint can be widened.' + citation
        translated = '可以扩大公共端点的开放范围。<sup>[[8]](#references)</sup>'
        repaired = '可以扩大公共端点的开放范围。' + citation

        self.assertEqual(preserve_reference_markup(source, translated), repaired)
        self.assertFalse(protected_markup_is_intact(source, translated))
        self.assertTrue(protected_markup_is_intact(source, repaired))
        self.assertEqual([source[start:end] for start, end in protected_markup_spans(source)], [citation])

    def test_preserves_blank_lines_and_line_endings_after_a_reference(self):
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=newline):
                source = newline.join([
                    "## References", "", "- [1] [English title](https://example.org/help)  ",
                    "", "{{#include ../banners/footer.md}}", "",
                ])
                french = source.replace("English title", "Titre français")
                model_output = french.replace("[1]", "[7]").replace("example.org", "example.com")
                self.assertEqual(preserve_reference_markup(source, model_output), french)

    def test_restores_citations_numbers_and_urls_but_keeps_translated_titles(self):
        source = '''Claim.<sup>[[1]](#references)[[2]](#references)</sup>

## References

- [1] [First source](https://example.com/one)
- [2] [Second source](https://example.com/two)'''
        translated = '''Afirmación.<sup>[[9]](#references)</sup><sup>[[8]](#references)</sup>

## References

- [9] [Primera fuente](https://invalid.example/one)
- [8] [Segunda fuente](https://invalid.example/two)'''

        self.assertEqual(preserve_reference_markup(source, translated), source)

        translated = '''Afirmación.<sup>[[9]](#references)[[8]](#references)</sup>

## References

- [9] [Primera fuente](https://invalid.example/one)
- [8] [Segunda fuente](https://invalid.example/two)'''
        self.assertEqual(
            preserve_reference_markup(source, translated),
            '''Afirmación.<sup>[[1]](#references)[[2]](#references)</sup>

## References

- [1] [Primera fuente](https://example.com/one)
- [2] [Segunda fuente](https://example.com/two)''',
        )

    def test_falls_back_when_references_heading_is_translated(self):
        source = '''Claim.<sup>[[1]](#references)</sup>

## References

- [1] [Source](https://example.com/source)'''
        translated = '''Afirmación.<sup>[[1]](#references)</sup>

## Referencias

- [1] [Fuente](https://example.com/source)'''

        self.assertEqual(preserve_reference_markup(source, translated), source)

    def test_leaves_text_without_references_unchanged(self):
        self.assertEqual(
            preserve_reference_markup('Original prose', 'Translated prose'),
            'Translated prose',
        )


if __name__ == '__main__':
    unittest.main()
