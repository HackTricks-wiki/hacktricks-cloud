import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from segment_translator import plan_page, request_segments
from translation_matrix import LANGUAGES, TRANSLATION_LOCALES


class ExplicitLanguagePromptTests(unittest.TestCase):
    def test_every_configured_locale_has_an_explicit_prompt_language(self):
        segment = plan_page('Read the security guide.\n').segments[0]
        for name, code in LANGUAGES:
            with self.subTest(language=code):
                client = Mock()
                client.chat.completions.create.return_value = SimpleNamespace(choices=[SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps({'segments':[{'id':segment.ident,'text':'test'}]})))])
                request_segments(client, 'test-model', code, [segment], feedback='wrong language',
                                 previous='rejected wrong-language text', review_copies=True)
                messages = client.chat.completions.create.call_args.kwargs['messages']
                expected = TRANSLATION_LOCALES.get(code, name) + f' (locale {code})'
                for message in messages[:-1]:
                    self.assertIn(expected, message['content'])
                self.assertNotIn('rejected wrong-language text', str(messages))
                self.assertNotIn('Translate the text values into it.', str(messages))

    def test_full_language_name_remains_supported(self):
        segment = plan_page('Read the guide.\n').segments[0]
        client = Mock()
        client.chat.completions.create.return_value = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=json.dumps({'segments':[{'id':segment.ident,'text':'test'}]})))])
        request_segments(client, 'test-model', 'Italian', [segment])
        self.assertIn('into Italian.', client.chat.completions.create.call_args.kwargs['messages'][0]['content'])


if __name__ == '__main__':
    unittest.main()
