import contextlib
from collections import Counter
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from segment_translator import (
    PagePlan, Segment, TranslationMemory, escape_new_block_marker, mask_inline, plan_page, segment_cache_key,
    normalize_edge_whitespace, normalize_fragment_boundaries, render_translated_segment,
    restore_tag_boundary_spaces, url_identifier_title, tag_inline, translate_page, unmask_inline,
    validate_segment, request_segments, technical_literal_copy, foreign_quoted_names, IMAGE_ALT_CHANGED,
    SPANISH_LEAF, spanish_leaf, identifier_name_copy, identifier_token, keep_reference_number,
)
from translation_quality import copied_prose, copied_reader_labels, markdown_problems, reader_text
from translator import check_page_structure


class FakeCompletions:
    def __init__(self, transform, *, reject_schema=False, break_first_batch=False):
        self.transform = transform
        self.reject_schema = reject_schema
        self.break_first_batch = break_first_batch
        self.calls = []
        self.requests = []

    def create(self, **kwargs):
        if self.reject_schema and "response_format" in kwargs:
            self.reject_schema = False
            raise ValueError("response_format json_schema unsupported")
        rows = json.loads(kwargs["messages"][-1]["content"])["segments"]
        self.calls.append([row["id"] for row in rows])
        self.requests.append(kwargs)
        if self.break_first_batch and len(self.calls) == 1:
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="not JSON"))])
        output = {"segments": [{"id": row["id"], "text": self.transform(row["id"], row["text"], len(self.calls))}
                               for row in rows]}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(output)))])


class SegmentTranslatorTests(unittest.TestCase):
    def test_stripped_identity_preserves_nested_emphasis_and_adjacent_code(self):
        for source in (
            'The attacker says: *"You do not have to *create* it, just **restate** it."*\n',
            'JS accepts **backticks** **` `` `** .\n',
        ):
            plan = plan_page(source)
            translated = {}
            for segment in plan.segments:
                candidate = normalize_edge_whitespace(segment, segment.masked.strip())
                candidate = restore_tag_boundary_spaces(segment, candidate)
                candidate = escape_new_block_marker(segment, candidate)
                translated[segment.ident] = unmask_inline(segment, candidate)
            self.assertEqual(plan.assemble(translated)[0], source)

    def test_moved_emphasis_on_identical_visible_text_is_rejected(self):
        source = '*"You do not have to *create* it, just **restate** it."*'
        broken = '*"You do not have to* create *it, just **restate** it."*'
        self.assertIn('changed Markdown emphasis, strikethrough, or hard line breaks',
                      markdown_problems(source, broken, allow_inline_reorder=True))

    def test_translated_emphasis_nesting_is_preserved(self):
        source = 'The attacker says: *"You do not have to *create* it, just **restate** it."*'
        broken = 'El atacante dice: *"No tienes que* crear *contenido prohibido, solo **resúmelo**"*.'
        good = 'El atacante dice: *"No tienes que *crear* contenido prohibido, solo **resúmelo**"*.'
        problem = 'changed Markdown emphasis, strikethrough, or hard line breaks'
        self.assertIn(problem, markdown_problems(source, broken, allow_inline_reorder=True))
        self.assertNotIn(problem, markdown_problems(source, good, allow_inline_reorder=True))
        self.assertNotIn(problem, markdown_problems('**a** y *b*', '*b* y **a**', allow_inline_reorder=True))

    def test_html_code_contents_are_not_exposed_to_the_model(self):
        source = '<summary><strong><code>spawn</code> exploitation</strong></summary>\n'
        plan = plan_page(source)
        self.assertTrue(plan.segments)
        self.assertTrue(all('spawn' not in segment.masked for segment in plan.segments))
        self.assertTrue(any('exploitation' in segment.masked for segment in plan.segments))
        self.assertEqual(plan.assemble({segment.ident: segment.original.replace('exploitation', 'explotación')
                                        for segment in plan.segments})[0],
                         '<summary><strong><code>spawn</code> explotación</strong></summary>\n')
        fenced = '```html\n<code>spawn</code> exploitation\n```\n'
        self.assertFalse(plan_page(fenced).segments)
        self.assertEqual(plan_page(fenced).assemble({})[0], fenced)

    def test_plan_preserves_markdown_outside_inline_leaf_text(self):
        source = (
            "---\ntitle: English title\n---\n\n"
            "# Guide\n\n"
            "- [ ] Read **the guide** with `tool --flag` and [the link](https://example.test/a).\n"
            "> [!NOTE]\n> Keep the warning.\n\n"
            "| Name | Meaning |\n| --- | --- |\n| Key | The value |\n\n"
            "```bash\necho 'Do not translate this code'\n```\n\n"
            "<details>\n<summary>Show the explanation</summary>\n</details>\n\n"
            "{{#include ./banners/training.md}}\n"
        )
        plan = plan_page(source)
        self.assertGreaterEqual(len(plan.segments), 7)
        self.assertFalse(any("echo 'Do not translate" in item.original for item in plan.segments))
        self.assertFalse(any("title: English" in item.original for item in plan.segments))
        self.assertFalse(any("| --- |" in item.original for item in plan.segments))
        self.assertTrue(any("Show the explanation" in item.original for item in plan.segments))
        output, replacements = plan.assemble({segment.ident: segment.original.replace("Guide", "Leitfaden")
                                               for segment in plan.segments})
        self.assertEqual(plan.strip_segment_text(output, replacements), plan.skeleton())
        self.assertIn("echo 'Do not translate this code'", output)
        self.assertIn("| --- | --- |", output)
        self.assertEqual(markdown_problems(source, output), [])

    def test_long_prose_splits_at_sentences_without_splitting_inline_markup(self):
        source = (
            "The **first important explanation** describes `long.code.name` and its effect on "
            "a reader who follows the complete example across several lines of prose and many details. "
            "The second explanation describes [the linked guide](docs/guide.md) and another "
            "long sequence of useful instructions that should be translated as a separate unit. "
            "The final explanation remains a third sentence with `another.code` and its own words.\n"
        )
        plan = plan_page(source)
        self.assertEqual(len(plan.segments), 3)
        self.assertEqual(plan.assemble({})[0], source)
        self.assertTrue(all(unmask_inline(segment, segment.masked) == segment.original for segment in plan.segments))

    def test_dense_protected_prose_splits_at_safe_clause_boundaries(self):
        source = (
            "**Basic `roles/editor` grants the complete toolkit.** "
            "Despite the split above, `gcloud iam roles describe roles/editor` shows Editor includes "
            "**all of** `compute.packetMirrorings.create/delete/get/list/update` **AND** "
            "`compute.networks.mirror` **AND** `compute.subnetworks.mirror` — so an Editor "
            "can create the policy *and* authorize the mirrored sources without a specialized "
            "`packetMirroringUser` plus `packetMirroringAdmin` combination.\n"
        )
        plan = plan_page(source)
        self.assertGreaterEqual(len(plan.segments), 2)
        self.assertTrue(all(len(item.original) <= 300 for item in plan.segments))
        self.assertEqual(plan.assemble({})[0], source)
        self.assertTrue(all(unmask_inline(item, item.masked) == item.original for item in plan.segments))
        split_groups = [item for item in plan.segments if item.context]
        self.assertTrue(split_groups)
        self.assertEqual(len({item.context_group for item in split_groups}), 1)
        self.assertTrue(all(item.context == source.rstrip("\n") for item in split_groups))
        completions = FakeCompletions(lambda _ident, text, _attempt: text)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        with patch("segment_translator.validate_segment", return_value=(True, "")):
            _output, stats = translate_page(source, "ja", "test-model", client, chunk_size=1)
        self.assertEqual(completions.calls[0], [item.ident for item in split_groups])
        self.assertTrue(all("context" in row for row in json.loads(
            completions.requests[0]["messages"][-1]["content"])["segments"]))
        self.assertEqual(stats["bare_space_splits"], sum(item.bare_space_split for item in plan.segments))

    def test_bare_space_fragments_carry_sentence_context_and_count(self):
        source = ("The attacker can use access to read private records and pivot to another service " * 6).strip() + ".\n"
        plan = plan_page(source)
        self.assertGreaterEqual(len(plan.segments), 2)
        self.assertGreaterEqual(sum(item.bare_space_split for item in plan.segments), 1)
        self.assertTrue(all(item.context == source.rstrip("\n") for item in plan.segments))

    def test_inline_protection_round_trips_code_links_html_and_citations(self):
        source = ('Read `task_for_pid()` and [the guide](https://example.test/a) '
                  '<span class="tag">carefully</span><sup>[[1]](#references)</sup>.')
        masked, protected = mask_inline(source)
        self.assertNotIn("task_for_pid()", masked)
        self.assertNotIn("https://example.test/a", masked)
        self.assertNotIn('<span class="tag">', masked)
        self.assertNotIn('<sup>[[1]](#references)</sup>', masked)
        segment = plan_page(source).segments[0]
        self.assertEqual(segment.protected, protected)
        self.assertEqual(unmask_inline(segment, segment.masked), source)

    def test_url_label_link_keeps_one_paired_destination(self):
        source = "Try payloads at [https://try.example.org](https://try.example.org) now.\n"
        segment = plan_page(source).segments[0]
        self.assertIn("<a0><x1/></a0>", segment.masked)
        self.assertEqual(unmask_inline(segment, segment.masked), segment.original)
        candidate = segment.masked.replace("Try payloads at", "Probiere Nutzlasten unter").replace("now", "jetzt")
        self.assertEqual(markdown_problems(segment.original, unmask_inline(segment, candidate)), [])

    def test_escaped_pipe_and_parenthesis_inside_table_cell_are_segmented(self):
        source = (
            "| File | Meaning |\n| --- | --- |\n"
            r"| symboliclogical.py | Replaces AND and OR logical operators with their symbolic counterparts \(&& and \|\|\) |" + "\n"
        )
        plan = plan_page(source)
        cells = [segment for segment in plan.segments if "Replaces AND and OR" in segment.original]
        self.assertEqual(len(cells), 1)
        self.assertIn(r"\|\|", cells[0].original)
        self.assertEqual(unmask_inline(cells[0], cells[0].masked), cells[0].original)
        self.assertEqual(plan.assemble({})[0], source)

    def test_short_code_is_visible_to_model_but_restored_by_id(self):
        source = "Set `signInAudience = AzureADMyOrg` and `passwordCredentials` here.\n"
        segment = plan_page(source).segments[0]
        self.assertIn("<c0>signInAudience = AzureADMyOrg</c0>", segment.masked)
        changed = segment.masked.replace("signInAudience = AzureADMyOrg", "modified by model")
        self.assertEqual(unmask_inline(segment, changed), segment.original)
        with self.assertRaisesRegex(ValueError, "changed protected Markdown placeholders"):
            unmask_inline(segment, changed.replace("<c1>", "<c0>").replace("</c1>", "</c0>"))

    def test_restores_commonmark_boundaries_after_translated_emphasis(self):
        cases = [
            ("**Minimum permissions:** Microsoft Graph app roles.\n",
             "<b0>最低权限：</b0>Microsoft Graph 应用角色。"),
            ("Thymeleaf supports _expression inlining_ in templates.\n",
             "Thymeleaf は <i0>式のインライン化</i0>がテンプレートで使えます。"),
            ("The **important:** permission is required.\n",
             "<b0>重要：</b0>Microsoft 権限が必要です。"),
        ]
        for source, candidate in cases:
            with self.subTest(source=source):
                segment = plan_page(source).segments[0]
                repaired = restore_tag_boundary_spaces(segment, candidate)
                translated = unmask_inline(segment, repaired)
                self.assertEqual(markdown_problems(segment.original, translated), [])

    def test_underscore_emphasis_after_japanese_letter_gets_word_boundary(self):
        source = "Thymeleaf also offers _expression preprocessing_, using `__...__` in templates."
        segment = plan_page(source).segments[0]
        candidate = "Thymeleafは<i0>式の前処理</i0>を提供し、<c2>__...__</c2>を使います。"
        repaired = restore_tag_boundary_spaces(segment, candidate)
        self.assertIn("は <i0>", repaired)
        self.assertEqual(validate_segment(segment, repaired, "ja"), (True, ""))

    def test_punctuation_only_bold_does_not_expand_to_translated_phrase(self):
        source = (
            "Use **@import** with **blind page CSS** "
            "[**blind-css-exfiltration**](https://example.test/tool)**.**"
        )
        segment = plan_page(source).segments[0]
        candidate = (
            "<b0>@import</b0> と <b2>ブラインドページの CSS</b2> に "
            "<a4><b5>blind-css-exfiltration</b5></a4><b8>で送信できます。</b8>"
        )
        repaired = restore_tag_boundary_spaces(segment, candidate)
        self.assertIn("で送信できます <b8>。</b8>", repaired)
        self.assertEqual(validate_segment(segment, repaired, "ja"), (True, ""))
        rendered = render_translated_segment(segment, repaired)
        self.assertIn("で送信できます。", rendered)
        self.assertNotIn("**。**", rendered)
        self.assertEqual(markdown_problems(segment.original, rendered), [])

    def test_leaf_in_a_script_the_branch_does_not_write_is_rejected_and_evicted(self):
        # Production: one tr "Logs generated" leaf came back in Russian and the
        # translation memory reused it on 126 Cloud pages; it leaves got
        # Ukrainian, Russian and Hebrew paragraphs.
        cases = (
            ("Logs generated", "Создаваемые журналы", "tr"),
            ("For more information about GameLift Servers access:", "Докладніше про доступ до GameLift Servers:", "it"),
            ("The existing execution role must allow the write.", "הרשאת הביצוע הקיימת חייבת לכלול הרשאת כתיבה.", "it"),
            ("The event is logged.", "L'evento è registrato.久久精品国产", "fr"),
        )
        for source, candidate, language in cases:
            with self.subTest(language=language, source=source):
                segment = plan_page(source + "\n").segments[0]
                self.assertEqual(validate_segment(segment, candidate, language), (False, "wrong language"))
                memory = TranslationMemory({segment_cache_key(segment): candidate})
                self.assertIsNone(memory.get_valid(segment, language))
        heading = plan_page("Poison defaults to affect future projects and folders\n").segments[0]
        self.assertEqual(validate_segment(heading, "将默认值投毒以影响未来的项目和文件夹", "ja"), (False, "wrong language"))
        self.assertEqual(validate_segment(heading, "将默认值投毒以影响未来的项目和文件夹", "ko"), (False, "wrong language"))
        self.assertEqual(validate_segment(heading, "既定値を汚染して将来のプロジェクトとフォルダに影響を与える", "ja"), (True, ""))
        self.assertEqual(validate_segment(heading, "기본값을 오염시켜 향후 프로젝트와 폴더에 영향을 줌", "ko"), (True, ""))
        self.assertEqual(validate_segment(heading, "将默认值投毒以影响未来的项目和文件夹", "zh"), (True, ""))
        segment = plan_page("Logs generated\n").segments[0]
        self.assertEqual(validate_segment(segment, "Створені журнали", "uk"), (True, ""))
        self.assertEqual(validate_segment(segment, "Oluşturulan günlükler", "tr"), (True, ""))
        quoted = plan_page("The group calls the tool Шпигунство.\n").segments[0]
        self.assertEqual(validate_segment(quoted, "Il gruppo chiama lo strumento Шпигунство.", "it"), (True, ""))

    def test_translated_noun_is_restored_inside_its_bold_pair(self):
        source = 'Use an **embed** **tag.**'
        segment = plan_page(source).segments[0]
        candidate = 'Використайте <b0>embed</b0> тег <b2>.</b2>'
        self.assertEqual(validate_segment(segment, candidate, 'uk'),
                         (False, 'bold phrase reduced to punctuation'))
        repaired = restore_tag_boundary_spaces(segment, candidate)
        self.assertIn('<b2>тег.</b2>', repaired)
        self.assertEqual(validate_segment(segment, repaired, 'uk'), (True, ''))
        self.assertEqual(markdown_problems(source, render_translated_segment(segment, repaired)), [])

    def test_multiword_bold_phrase_is_not_repaired_as_one_word(self):
        source = 'This is **remote code execution.** ok'
        segment = plan_page(source).segments[0]
        candidate = 'Esto es ejecución remota de código <b0>.</b0> ok'
        self.assertEqual(restore_tag_boundary_spaces(segment, candidate), candidate)
        self.assertEqual(validate_segment(segment, candidate, 'es'),
                         (False, 'bold phrase reduced to punctuation'))

    def test_fragment_boundary_space_is_removed_only_for_ja_and_zh(self):
        source = "One. Two."
        plan = PagePlan(source, (Segment("0000", 0, 5, "One. ", "One. ", ()),
                                 Segment("0001", 5, 9, "Two.", "Two.", ())))
        for language in ("ja", "zh", "ko"):
            with self.subTest(language=language):
                translated = {"0000": "説明。 ", "0001": "永続化"}
                normalize_fragment_boundaries(plan, translated, language)
                self.assertEqual(plan.assemble(translated)[0],
                                 "説明。永続化" if language in {"ja", "zh"} else "説明。 永続化")

    def test_fragment_boundary_keeps_hard_break_and_next_line_indent(self):
        # archive-extraction-path-traversal.md: the leaf ends with a
        # two-space hard break and the next leaf starts with the newline.
        source = "Written outside.  \nThis class."
        plan = PagePlan(source, (Segment("0000", 0, 18, "Written outside.  ", "Written outside.  ", ()),
                                 Segment("0001", 18, 30, "\nThis class.", "\nThis class.", ())))
        self.assertEqual(plan.assemble({})[0], source)
        for language in ("ja", "zh"):
            with self.subTest(language=language):
                translated = {"0000": "外部に書き込まれます。  ", "0001": "\nこの種類。"}
                normalize_fragment_boundaries(plan, translated, language)
                self.assertEqual(translated, {"0000": "外部に書き込まれます。  ",
                                              "0001": "\nこの種類。"})
                page = plan.assemble(translated)[0]
                self.assertEqual(markdown_problems(source, page), [])
        # Spaces that indent a line after a newline are kept too.
        plan = PagePlan("A.\n  B.", (Segment("0000", 0, 3, "A.\n", "A.\n", ()),
                                       Segment("0001", 3, 7, "  B.", "  B.", ())))
        translated = {"0000": "説明。\n", "0001": "  永続化。"}
        normalize_fragment_boundaries(plan, translated, "ja")
        self.assertEqual(translated["0001"], "  永続化。")

    def test_task_list_marker_is_restored_from_the_source(self):
        # protected-management-frames-pmf.md: zh returned "<x0/><x1/>记录…",
        # so "- [ ] Record" became "- []记录…", not a task list item.
        source = ("- [ ] Record MFPC and MFPR bits from the RSN capabilities.\n"
                  "- [x] Confirm the negotiated **PMF** state on clients.\n")
        plan = plan_page(source)
        first, second = plan.segments
        self.assertTrue(first.masked.startswith("<x0/> <x1/> "))
        candidates = {
            first.ident: "<x0/><x1/>从 RSN 能力中记录 MFPC 和 MFPR 位。",
            second.ident: " <x0/>×<x1/>确认客户端上协商的 <b2>PMF</b2> 状态。",
        }
        translated = {}
        for segment in plan.segments:
            repaired = restore_tag_boundary_spaces(segment, candidates[segment.ident])
            self.assertEqual(validate_segment(segment, repaired, "zh"), (True, ""))
            translated[segment.ident] = render_translated_segment(segment, repaired)
        page = plan.assemble(translated)[0]
        self.assertTrue(page.startswith("- [ ] 从 RSN"), page)
        self.assertIn("- [x] 确认", page)
        self.assertEqual(markdown_problems(source, page), [])
        # Brackets that are not a leading task marker are left alone.
        segment = plan_page("Use the `[ ]` notation.\n").segments[0]
        self.assertEqual(restore_tag_boundary_spaces(segment, segment.masked), segment.masked)

    def test_duplicate_callout_marker_from_context_is_removed(self):
        source = "> [!CAUTION]\n> **Read the warning.**\n"
        segment = plan_page(source).segments[0]
        self.assertIn("<x0/><x1/>", segment.masked)
        candidate = "<x0/><x1/>[!CAUTION]\n> <b2>警告を読んでください。</b2>"
        repaired = restore_tag_boundary_spaces(segment, candidate)
        self.assertNotIn("<x1/>[!CAUTION]", repaired)
        self.assertEqual(validate_segment(segment, repaired, "ja"), (True, ""))

    def test_adjacent_protected_code_keeps_separate_markdown_spans(self):
        source = "Role includes `very.long.identifier.path.with.multiple.technical.component.names`, `other.code` in a list."
        segment = plan_page(source).segments[0]
        self.assertIn("<x0/>", segment.masked)
        candidate = "ロールには <x0/><c1>other.code</c1> が含まれます。"
        repaired = restore_tag_boundary_spaces(segment, candidate)
        self.assertIn("<x0/> <c1>", repaired)
        self.assertEqual(validate_segment(segment, repaired, "ja"), (True, ""))

    def test_unexpected_code_tag_around_source_plain_word_is_removed(self):
        source = ("> [!NOTE]\n> The `get` permissions `compute.projects.get`, "
                  "`compute.instanceSettings.get`, `compute.instances.get`, "
                  "`compute.instanceTemplates.get`, and `compute.machineImages.get` "
                  "return metadata without any list permission.")
        segment = plan_page(source).segments[0]
        candidate = ("<x0/><x1/><c2>get</c2> 权限 <c3>compute.projects.get</c3>、"
                     "<c4>compute.instanceSettings.get</c4>、<c5>compute.instances.get</c5>、"
                     "<c6>compute.instanceTemplates.get</c6> 和 <c7>compute.machineImages.get</c7> "
                     "无需任何 <c0>list</c0> 权限即可返回元数据。")
        repaired = restore_tag_boundary_spaces(segment, candidate)
        self.assertIn("list 权限", repaired)
        self.assertNotIn("<c0>", repaired)
        self.assertEqual(validate_segment(segment, repaired, "zh"), (True, ""))
        invalid = candidate.replace("<c0>list</c0>", "<c0>invented</c0>")
        self.assertEqual(validate_segment(segment, restore_tag_boundary_spaces(segment, invalid), "zh")[0], False)

    def test_repairs_code_closing_tag_fused_with_korean_particle(self):
        source = (Path(__file__).resolve().parents[1] /
                  "src/pentesting-cloud/gcp-security/gcp-post-exploitation/gcp-compute-post-exploitation.md")
        segment = next(item for item in plan_page(source.read_text()).segments if item.ident == "0410")
        candidate = ("<x0/><x1/><b2>기본 <c3>roles/editor</c3> 역할은 라우터/경로 변조 도구 전체를 사용할 수 있습니다.</b2> "
                     "<c5>compute.routers.create/update/delete/use/updateRoutePolicy</c5>와 "
                     "<c6>compute.routes.create/delete</c6>는 모두 <b7><c8>roles/editor</c8></b7> "
                     "(및 <c10>roles/owner</c10)에 포함되어 있으며, ")
        repaired = restore_tag_boundary_spaces(segment, candidate)
        self.assertIn("</c10>)", repaired)
        self.assertEqual(validate_segment(segment, repaired, "ko"), (True, ""))

    def test_bold_plus_keeps_source_spaces_next_to_chinese_prose(self):
        source = ("So the offensive minimum is `packetMirroringUser` on the policy **+** "
                  "`subnetworks.mirror`/`networks.mirror` (`packetMirroringAdmin`) on the "
                  "mirrored target **+** LB perms for the collector ILB. ")
        segment = plan_page(source).segments[0]
        candidate = ("因此，攻击所需的最低权限是：对策略具有 <c0>packetMirroringUser</c0> 权限，"
                     "<b1>+</b1>对被镜像目标具有 <c3>subnetworks.mirror</c3>/<c4>networks.mirror</c4>"
                     "（<c5>packetMirroringAdmin</c5>）权限，<b6>+</b6>用于收集器 ILB 的负载均衡器权限。 ")
        repaired = restore_tag_boundary_spaces(segment, candidate)
        self.assertIn("， <b1>+</b1> 对", repaired)
        self.assertIn("， <b6>+</b6> 用", repaired)
        self.assertEqual(validate_segment(segment, repaired, "zh"), (True, ""))

    def test_link_prose_retry_explains_outside_label_requirement(self):
        source = "You can check an [**exploit using this technique here**](https://example.test/ctf)."
        segment = plan_page(source).segments[0]
        completions = FakeCompletions(lambda _ident, text, _attempt: text)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        request_segments(client, "test-model", "ja", [segment],
                         feedback="emptied prose in Markdown paragraphs", previous="<a0>translated</a0>")
        system = " ".join(message["content"] for message in completions.requests[0]["messages"]
                          if message["role"] == "system")
        self.assertIn("Keep some translated prose outside", system)

    def test_wrong_language_retry_does_not_echo_rejected_foreign_prose(self):
        segment = plan_page("The operator opened a shell in the container.\n").segments[0]
        completions = FakeCompletions(lambda _ident, text, _attempt: text)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        rejected = "Käyttäjä avasi komentotulkin säiliössä."
        request_segments(client, "gpt-6-luna", "Italian", [segment],
                         feedback="wrong language", previous=rejected)
        messages = completions.requests[0]["messages"]
        system = " ".join(message["content"] for message in messages if message["role"] == "system")
        self.assertIn("afresh into Italian", system)
        self.assertNotIn(rejected, system)
        self.assertNotIn("Previous response:", system)

    def test_retry_names_missing_bold_and_punctuation_only_tags(self):
        source = ("Use **@import** with **blind page CSS** "
                  "[**blind-css-exfiltration**](https://example.test/tool)**.**")
        segment = plan_page(source).segments[0]
        completions = FakeCompletions(lambda _ident, text, _attempt: text)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        request_segments(client, "test-model", "ja", [segment],
                         feedback="protected Markdown changed",
                         previous="<b0>@import</b0> <a4><b5>blind-css-exfiltration</b5></a4><b8>。</b8>")
        system = " ".join(message["content"] for message in completions.requests[0]["messages"]
                          if message["role"] == "system")
        self.assertIn("Missing source tags: <b2>, </b2>", system)
        self.assertIn("<b2>blind page CSS</b2>", system)
        self.assertIn("bold tags that wrap only punctuation", system)

    def test_retry_requires_source_emphasis_nesting_to_be_preserved(self):
        source = "The attacker can **append a *non-default* certificate extension**."
        segment = plan_page(source).segments[0]
        completions = FakeCompletions(lambda _ident, text, _attempt: text)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        request_segments(client, "test-model", "fr", [segment],
                         feedback="changed Markdown emphasis, strikethrough, or hard line breaks",
                         previous="L'attaquant peut <b0>ajouter une <i1>extension</i1></b0>.")
        system = " ".join(message["content"] for message in completions.requests[0]["messages"]
                          if message["role"] == "system")
        self.assertIn("exact source nesting hierarchy", system)
        self.assertIn("do not move a nested tag outside its source parent", system)

    def test_target_grammar_may_reorder_link_and_code_in_same_block(self):
        source = ("Look for **`Update application – Certificates and secrets management`** in "
                  "[Az - Entra ID Logs & Monitoring](../../az-services/az-entra-id-logs.md)."
                  "<sup>[[1]](#references)</sup>")
        segment = plan_page(source).segments[0]
        candidate = ("<a3>Az - Entra ID Logs & Monitoring</a3>で "
                     "<b0><c1>Update application – Certificates and secrets management</c1></b0> "
                     "を探します。<x5/>")
        self.assertEqual(validate_segment(segment, candidate, "ja"), (True, ""))
        rendered = unmask_inline(segment, candidate)
        self.assertEqual(check_page_structure(source, rendered, "ja", allow_inline_reorder=True)[1], [])
        self.assertEqual(markdown_problems(source, rendered), ["moved Markdown links, images, or inline code"])
        self.assertFalse(validate_segment(segment, candidate.replace("<a3>", ""), "ja")[0])
        self.assertFalse(validate_segment(segment, candidate.replace("<a3>", "<a3><a3>"), "ja")[0])

    def test_segment_reorder_still_rejects_moving_code_between_paragraphs(self):
        source = "Use `fetch` to get the form.\n\nUse `send` to return the form.\n"
        swapped = "Utilisez `send` pour obtenir le formulaire.\n\nUtilisez `fetch` pour le retourner.\n"
        self.assertEqual(markdown_problems(source, swapped, allow_inline_reorder=True),
                         ["moved Markdown links, images, or inline code"])

    def test_repairs_known_closing_tag_fused_with_cjk_punctuation(self):
        source = "The audit trail **does not show data leaving**, so check `storage.googleapis.com`.\n"
        segment = plan_page(source).segments[0]
        candidate = "監査ログには<b0>データの持ち出しは記録されません</b0。そのため、<c2>storage.googleapis.com</c2>を確認してください。"
        repaired = restore_tag_boundary_spaces(segment, candidate)
        self.assertIn("</b0>。", repaired)
        self.assertEqual(markdown_problems(segment.original, unmask_inline(segment, repaired)), [])

    def test_moves_whitespace_outside_nested_emphasis_tags(self):
        source = "Setting **an extra check on *users* at launch** requires `actAs`.\n"
        segment = plan_page(source).segments[0]
        candidate = "設定により追加される<b0> <i1>ユーザー</i1>への確認</b0>には<c4>actAs</c4>が必要です。"
        repaired = restore_tag_boundary_spaces(segment, candidate)
        self.assertIn(" <b0><i1>", repaired)
        self.assertEqual(markdown_problems(segment.original, unmask_inline(segment, repaired)), [])

    def test_code_and_runtime_class_identifier_are_not_prose(self):
        source = "`{{ request }}` - com.hubspot.content.hubl.context.TemplateContextRequest@23548206\n"
        self.assertEqual(plan_page(source).segments, ())

    def test_bare_url_link_with_parenthesized_path_is_not_prose(self):
        url = "https://example.test/Server-Side-Template-Injection-(SSTI)-in-ASP.NET-Razor/"
        source = f"[{url}](<{url}>)\n"
        self.assertEqual(plan_page(source).segments, ())
        sentence = "Try " + source
        segment = plan_page(sentence).segments[0]
        self.assertIn("<a0><x1/></a0>", segment.masked)
        self.assertEqual(unmask_inline(segment, segment.masked), segment.original)
        self.assertEqual(plan_page(sentence).assemble({})[0], sentence)

    def test_file_attachment_name_is_excluded_from_reader_prose(self):
        attachment = "{{#file}}\nEN-Server-Side-Template-Injection-RCE-For-The-Modern-Web-App-BlackHat-15 (1).pdf\n{{#endfile}}"
        source = "## Related Help\n\n" + attachment
        translated = "## 関連するヘルプ\n\n" + attachment
        self.assertNotIn("Server-Side", reader_text(translated))
        self.assertFalse(copied_prose(source, translated))

    def test_chinese_clause_with_many_api_identifiers_is_accepted(self):
        source = (
            "Correlate AuditLogs, MicrosoftGraphActivityLogs (an `addPassword` request on the blueprint "
            "application), and AADServicePrincipalSignInLogs (ServicePrincipalCredentialKeyId, "
            "ClientCredentialType, Agent.agentType) via SignInActivityId / UniqueTokenIdentifier / IP / user-agent."
        )
        segment = plan_page(source).segments[0]
        candidate = (
            "通过 SignInActivityId / UniqueTokenIdentifier / IP / 用户代理，关联 AuditLogs、"
            "MicrosoftGraphActivityLogs（针对蓝图应用的 <c0>addPassword</c0> 请求）和 "
            "AADServicePrincipalSignInLogs（ServicePrincipalCredentialKeyId、ClientCredentialType、"
            "Agent.agentType）。"
        )
        self.assertEqual(validate_segment(segment, candidate, "zh"), (True, ""))

    def test_chinese_fragment_with_english_prose_is_rejected(self):
        source = "This permission allows the attacker to read every secret in the vault and pivot."
        segment = plan_page(source).segments[0]
        candidate = "此权限 allows the attacker to read every secret in the vault and pivot."
        self.assertEqual(validate_segment(segment, candidate, "zh"), (False, "English phrase copied"))

    def test_polish_article_title_is_not_english_copy_in_japanese(self):
        source = ("**Reference:** [Wykradanie danych w świetnym stylu – czyli jak wykorzystać "
                  "CSS-y do ataków na webaplikację]"
                  "(https://sekurak.pl/wykradanie-danych-w-swietnym-stylu-czyli-jak-wykorzystac-css-y-do-atakow-na-webaplikacje/)"
                  "<sup>[[17]](#references)</sup>")
        segment = plan_page(source).segments[0]
        candidate = ("<b0>参考：</b0> <a2>Wykradanie danych w świetnym stylu – czyli jak wykorzystać "
                     "CSS-y do ataków na webaplikację</a2><x4/>")
        self.assertEqual(validate_segment(segment, candidate, "ja"), (True, ""))

    def test_polish_title_does_not_hide_copied_english_beside_link(self):
        title = "Wykradanie danych w świetnym stylu – czyli jak wykorzystać CSS-y do ataków na webaplikację"
        source = (f"See [{title}](https://sekurak.pl/article) because the attacker can read "
                  "every secret in the vault.")
        segment = plan_page(source).segments[0]
        candidate = (f"<a0>{title}</a0> を参照してください。"
                     "because the attacker can read every secret in the vault。")
        self.assertEqual(validate_segment(segment, candidate, "ja"), (False, "English phrase copied"))

    SPANISH_CITED_TITLE = ("[**La casa de papel. HackOn CTF 2024**]"
                           "(https://7rocky.github.io/en/ctf/other/hackon-ctf/la-casa-de-papel/)"
                           "<sup>[[3]](#references)</sup>")

    def test_cited_spanish_title_stays_exact_in_spanish(self):
        source = f"- {self.SPANISH_CITED_TITLE}\n"
        segment = plan_page(source).segments[0]
        self.assertEqual(segment.original, self.SPANISH_CITED_TITLE)
        self.assertEqual(validate_segment(segment, segment.masked, "es"), (True, ""))
        completions = FakeCompletions(lambda _ident, text, _attempt: text)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, stats = translate_page(source, "es", "test-model", client)
        self.assertEqual(output, source)
        self.assertEqual(stats["retried"], 0)

    def test_copied_english_sentence_is_still_rejected_in_spanish(self):
        sentence = ("The attacker can overwrite the bk_nextsize pointer of a chunk that is "
                    "already in the large bin.")
        url = "https://7rocky.github.io/en/ctf/other/hackon-ctf/la-casa-de-papel/"
        for source in (
            sentence,
            f"{self.SPANISH_CITED_TITLE} {sentence}",
            f"{sentence} {self.SPANISH_CITED_TITLE}",
            f"[**La casa de papel. {sentence}**]({url})<sup>[[3]](#references)</sup>",
        ):
            with self.subTest(source=source[:40]):
                segment = plan_page(source).segments[0]
                self.assertEqual(validate_segment(segment, segment.masked, "es"),
                                 (False, "English prose copied"))

    def test_untranslated_english_cited_link_label_is_rejected(self):
        url = "https://example.test/write-up"
        for label in ("**How the attacker abuses the large bin to overwrite memory**",
                      "**Exploiting large bin attack in glibc**",
                      "Large bin attack explained"):
            with self.subTest(label=label):
                segment = plan_page(f"- [{label}]({url})<sup>[[3]](#references)</sup>\n").segments[0]
                self.assertEqual(validate_segment(segment, segment.masked, "es"),
                                 (False, "English prose copied"))
        # The exemption needs the citation and an already-localized target title.
        uncited = plan_page("- [**La casa de papel. HackOn CTF 2024**](https://example.test/a)\n").segments[0]
        self.assertEqual(validate_segment(uncited, uncited.masked, "es"), (False, "English prose copied"))
        cited = plan_page(f"- {self.SPANISH_CITED_TITLE}\n").segments[0]
        self.assertEqual(validate_segment(cited, cited.masked, "en"), (False, "English prose copied"))

    # Exact leaves rejected in Cloud Spanish run 47093269414 (segments 0014, 0041, 0088).
    TECHNICAL_LITERAL_LEAVES = (
        "  - POST /api/v0/compliance/profiles/search<sup>[[1]](#references)[[7]](#references)</sup>\n",
        "- [2] [TokenBasedRememberMeServices2.java (Jenkins 2.470)](https://github.com/jenkinsci/jenkins/blob/"
        "jenkins-2.470/core/src/main/java/hudson/security/TokenBasedRememberMeServices2.java)\n",
        "- [5] [Chromium password_recovery_manager.cc (21ab65a)](https://github.com/chromium/chromium/blob/"
        "21ab65accce03fd01050a096f536ca14c6040454/chrome/credential_provider/gaiacp/password_recovery_manager.cc)\n",
    )

    def test_unchanged_endpoint_and_cited_source_file_are_accepted(self):
        for source in self.TECHNICAL_LITERAL_LEAVES:
            with self.subTest(source=source[:50]):
                segment = plan_page(source).segments[0]
                self.assertEqual(validate_segment(segment, segment.masked, "es"), (True, ""))

    def test_prose_around_endpoints_and_source_files_is_still_rejected(self):
        jenkins = "https://github.com/jenkinsci/jenkins/blob/jenkins-2.470/core/src/main/java/hudson/security/"
        for source in (
            "- Affected endpoint: POST /api/v0/compliance/profiles/search<sup>[[1]](#references)</sup>\n",
            "- POST /api/v0/compliance/profiles/search to list every profile\n",
            "- Send a POST request to /api/v0/compliance/profiles/search\n",
            # The file name must be the file that the URL opens.
            f"- [2] [How TokenBasedRememberMeServices2.java works]({jenkins}TokenBasedRememberMeServices2.java)\n",
            f"- [2] [TokenBasedRememberMeServices2.java (Jenkins security fix)]({jenkins}TokenBasedRememberMeServices2.java)\n",
            f"- [2] [Jenkins Security Advisory]({jenkins}TokenBasedRememberMeServices2.java)\n",
            # Domain names are not file names, and article slugs are not project names.
            "- [3] [medium.com - Introduction To Frida](https://medium.com/infosec-adventures/introduction-to-frida-5a3f51595ca1)\n",
            "- [22] [Horizon3.ai - Unsafe at Any Speed](https://horizon3.ai/attack-research/disclosures/unsafe-at-any-speed/)\n",
        ):
            with self.subTest(source=source[:60]):
                segment = plan_page(source).segments[0]
                self.assertEqual(validate_segment(segment, segment.masked, "es"),
                                 (False, "English prose copied"))

    # Exact leaves rejected three times as "English prose copied" in Cloud wave
    # 47132806381: es and pl segment 0164, pt segment 0282, pl segment 0013.
    # Each copy is the correct translation: a command, an API page title made of
    # an operation and product names, and a shell variable assignment.
    WAVE_TECHNICAL_LEAVES = (
        "- [26] [gh auth token](https://cli.github.com/manual/gh_auth_token)\n",
        "- [13] [CreateProcessingJob - Amazon SageMaker](https://docs.aws.amazon.com/sagemaker/latest/"
        "APIReference/API_CreateProcessingJob.html)\n",
        "- Vars:\n  - REGION=us-east-1\n",
        "AWS_REGION=eu-west-1\n",
        # Swahili run 47129810896, aws-dynamodb-post-exploitation segment 0404.
        "- [15] [CreateBackup - Amazon DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/"
        "APIReference/API_CreateBackup.html)\n",
    )

    def test_unchanged_command_api_title_and_assignment_are_accepted(self):
        for source in self.WAVE_TECHNICAL_LEAVES:
            for segment in plan_page(source).segments:
                if segment.original.strip() == "Vars:":
                    continue
                for language in ("es", "pl", "pt", "sw"):
                    with self.subTest(source=segment.original[:50], language=language):
                        self.assertEqual(validate_segment(segment, segment.masked, language), (True, ""))

    def test_prose_around_commands_api_titles_and_assignments_is_still_rejected(self):
        api = "https://docs.aws.amazon.com/sagemaker/latest/APIReference/API_CreateProcessingJob.html"
        dynamodb = "https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_CreateBackup.html"
        for source in (
            # The title must be the command that the manual page URL spells out.
            "- [26] [gh is great for automation](https://cli.github.com/manual/gh_auth_token)\n",
            "- [26] [gh auth token explained](https://cli.github.com/manual/gh_auth_token)\n",
            "- [26] [Using gh auth token](https://cli.github.com/manual/gh_auth_token)\n",
            "- [26] [gh auth token](https://example.test/blog/how-to-use-the-cli)\n",
            # The operation must be the one the API page names, with at most two project names.
            f"- [13] [How CreateProcessingJob works - Amazon SageMaker]({api})\n",
            f"- [13] [CreateProcessingJob - Amazon SageMaker Developer Guide]({api})\n",
            f"- [13] [Processing jobs - Amazon SageMaker]({api})\n",
            "- [13] [CreateProcessingJob - Amazon SageMaker](https://example.test/processing-jobs-guide)\n",
            # Joined words must spell a whole host or owner/repository part.
            f"- [15] [CreateBackup - Amazon Backup]({dynamodb})\n",
            f"- [15] [CreateBackup - Amazon DynamoDB Guide]({dynamodb})\n",
            f"- [15] [Backups - Amazon DynamoDB]({dynamodb})\n",
            # English prose next to an assignment is still English prose.
            "- Set REGION=us-east-1 before you run the script\n",
            "- REGION=us-east-1 selects the region for every call\n",
        ):
            with self.subTest(source=source[:60]):
                segment = plan_page(source).segments[0]
                self.assertEqual(validate_segment(segment, segment.masked, "es"),
                                 (False, "English prose copied"))

    def test_titles_made_only_of_names_may_stay_unchanged_without_url_evidence(self):
        # identifier_name_copy: every word is an identifier or a word of the host,
        # so the order of the names or the file the URL opens does not matter.
        dynamodb = "https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_CreateBackup.html"
        for source in ("- [2] [TokenBasedRememberMeServices2.java (Jenkins 2.470)](https://www.jenkins.io/security/advisory/)\n",
                       f"- [15] [CreateBackup - DynamoDB Amazon]({dynamodb})\n"):
            segment = plan_page(source).segments[0]
            self.assertEqual(validate_segment(segment, segment.masked, "es"), (True, ""), source)

    def test_space_inside_a_leading_bold_tag_does_not_move_the_list_content_column(self):
        # Hindi wave 47132806381 rejected aws-codebuild-untrusted-pr-webhook-bypass.md: the model
        # wrote "<b0> <c1>EVENT</c1> ...", the space moved before "**", and "1.  **" un-nested
        # the sub-list below the item.
        source = ("1. **`EVENT` filters allow untrusted triggers**\n"
                  "   - Common risky events: `PUSH`.\n")
        plan = plan_page(source)
        item = next(segment for segment in plan.segments if "untrusted" in segment.original)
        candidate = "<b0> <c1>EVENT</c1> फ़िल्टर अविश्वसनीय ट्रिगर की अनुमति देते हैं</b0>"
        repaired = restore_tag_boundary_spaces(item, normalize_edge_whitespace(item, candidate))
        self.assertEqual(repaired, "<b0><c1>EVENT</c1> फ़िल्टर अविश्वसनीय ट्रिगर की अनुमति देते हैं</b0>")
        self.assertEqual(unmask_inline(item, repaired), "**`EVENT` फ़िल्टर अविश्वसनीय ट्रिगर की अनुमति देते हैं**")
        # A space the source leaf has at its edge is kept.
        trailing = "<b0><c1>EVENT</c1> फ़िल्टर</b0> "
        self.assertEqual(restore_tag_boundary_spaces(item, trailing), "<b0><c1>EVENT</c1> फ़िल्टर</b0>")

    QUOTED_SPANISH_TITLE = ("- [**HackOn CTF 2024 “La casa de papel” challenge**]"
                            "(https://7rocky.github.io/en/ctf/other/hackon-ctf/la-casa-de-papel/)"
                            "<sup>[[3]](#references)</sup>\n")

    def test_quoted_spanish_title_stays_unchanged_in_greek(self):
        segment = plan_page(self.QUOTED_SPANISH_TITLE).segments[0]
        for title in ("“La casa de papel”", "«La casa de papel»"):
            candidate = f"<a0><b1>Πρόκληση {title} του HackOn CTF 2024</b1></a0><x4/>"
            self.assertEqual(validate_segment(segment, candidate, "el"), (True, ""))

    def test_quoted_foreign_title_does_not_hide_copied_english_in_greek(self):
        segment = plan_page(self.QUOTED_SPANISH_TITLE).segments[0]
        # The quoted name is only removed as a whole; English around it is still checked.
        candidate = "<a0><b1>HackOn CTF 2024 “La casa de papel” challenge</b1></a0><x4/>"
        self.assertEqual(validate_segment(segment, candidate, "el"), (False, "English prose copied"))
        # Copied English clause after the link and inside the link label.
        source = ("[**HackOn CTF 2024 “La casa de papel” challenge**](https://example.test/a) "
                  "lets you read every secret in the vault.\n")
        segment = plan_page(source).segments[0]
        title = "<a0><b1>Πρόκληση “La casa de papel” του HackOn CTF 2024</b1></a0>"
        for candidate in (f"{title} σας επιτρέπει to read every secret in the vault.",
                          "<a0><b1>Πρόκληση “La casa de papel” to read every secret</b1></a0> στο θησαυροφυλάκιο."):
            self.assertEqual(validate_segment(segment, candidate, "el"), (False, "English phrase copied"))
        # The exemption is only for link labels; the same quote in plain prose is still checked.
        source = "Solve the “La casa de papel” challenge.\n"
        segment = plan_page(source).segments[0]
        candidate = "Λύστε την πρόκληση “La casa de papel”."
        self.assertEqual(validate_segment(segment, candidate, "el"), (False, "English phrase copied"))
        # English words inside quotes are not a foreign name.
        source = "Explain the “read every secret” step of the attack.\n"
        segment = plan_page(source).segments[0]
        candidate = "Εξηγήστε το βήμα “read every secret” της επίθεσης."
        self.assertEqual(validate_segment(segment, candidate, "el"), (False, "English phrase copied"))
        self.assertEqual(foreign_quoted_names("the “API misuse” class and “read every secret”"), [])

    def test_short_copied_english_clause_in_chinese_is_rejected(self):
        source = "This permission lets the attacker read every secret stored in the vault and pivot to other subscriptions."
        segment = plan_page(source).segments[0]
        candidate = "此权限允许攻击者 read every secret stored in the vault，然后转向租户中的其他订阅。"
        self.assertEqual(validate_segment(segment, candidate, "zh"), (False, "English phrase copied"))

    def test_spelled_out_letters_are_a_literal_sample(self):
        source = ('Strip spaces so that tricks like "k i l l" or "p1rat3d" are detected as banned words.\n')
        segment = plan_page(source).segments[0]
        candidate = "Αφαιρέστε τα κενά ώστε να εντοπίζονται τεχνάσματα όπως «k i l l» ή «p1rat3d» ως απαγορευμένες λέξεις."
        self.assertEqual(validate_segment(segment, candidate, "el"), (True, ""))
        # A copied clause next to the spelled-out sample is still English prose.
        candidate = "Αφαιρέστε τα κενά ώστε «k i l l» ή «p1rat3d» are detected as banned words."
        self.assertEqual(validate_segment(segment, candidate, "el"), (False, "English phrase copied"))

    def test_product_names_from_the_english_book_may_stay_unchanged(self):
        import segment_translator
        book = segment_translator.name_corpus_prose("\n".join([
            "Data sits in Cosmos DB and secrets in Key Vault, sent by Event Hubs or Service Bus.",
            "We read Cosmos DB, then Key Vault, then Event Hubs, then Service Bus.",
            "Attackers abuse Cosmos DB with Key Vault while Event Hubs and Service Bus wait.",
            "Images live in Azure Container Registry so the Azure portal and Azure tenant agree.",
            "Pull from Azure Container Registry, check Azure Container Registry and Azure AD.",
            "We cover Windows Local Privilege Escalation and Client Side Template Injection here.",
            "See Windows Local Privilege Escalation or Client Side Template Injection again.",
            "Read Windows Local Privilege Escalation and Client Side Template Injection now.",
            "privilege escalation is common; privilege escalation paths and privilege escalation bugs.",
            "template injection works; template injection and template injection again.",
            "the client sends it, the client reads it and every client trusts the client.",
            "Enable GKE audit logging in GKE and audit logging for GKE projects in GKE.",
            "```\nKey Vault Key Vault Key Vault code is ignored\n```",
        ]))
        statistics = segment_translator.phrase_statistics(book)
        with patch.object(segment_translator, "_name_statistics", statistics):
            for source in ("Cosmos DB, Key Vault, Event Hubs, Service Bus\n",
                           "Azure Container Registry\n"):
                segment = plan_page(source).segments[0]
                self.assertEqual(validate_segment(segment, segment.masked, "fr"), (True, ""), source)
            for source in ("Windows Local Privilege Escalation\n", "Client Side Template Injection\n",
                           "GKE audit logging\n"):
                segment = plan_page(source).segments[0]
                self.assertFalse(validate_segment(segment, segment.masked, "fr")[0], source)

    def test_literal_leaves_may_stay_unchanged_and_prose_around_them_may_not(self):
        # Replayed from rejected leaves of Main run 47201127921 and Cloud run 47197637792.
        import segment_translator
        empty = (Counter(), Counter())
        accepted = (
            "application/xhtml+xml\n",
            "_image/png_ , _text/plain , application/octet-stream_\n",
            "_file.php#.png_\n",
            "SharpPrintNightmare (C#) / Invoke-Nightmare (PowerShell)\n",
            "sudo gdb --core=\\<path/core> --quiet\n",
            "adb shell screencap \\<filename>\n",
            "### adb shell screenrecord \\[options] \\<filename>\n",
            '\\<link rel="prerender" href=".."/>\n',
            '\\<form method="GET" action="...">\n',
            "Microsoft.ServiceBus/namespaces/[queues|topics]/authorizationRules/write\n",
            "- [4] [pwntools - pwnlib.fmtstr](https://docs.pwntools.com/en/stable/fmtstr.html)\n",
            "- [30] [0xdf — HTB: Nexus](https://0xdf.gitlab.io/2026/09/02/htb-nexus.html)\n",
        )
        rejected = (
            "Use application/xhtml+xml for the page\n",
            "adb shell screencap \\<filename> to take a screenshot\n",
            "adb shell screenrecord \\[options] records the screen to \\<filename>\n",
            '\\<form method="GET"> sends the values in the URL\n',
            "See [az vm boot-diagnostics](https://learn.microsoft.com/en-us/cli/azure/vm/boot-diagnostics)\n",
            "- [3] [Azure CLI az sig image-definition command reference]"
            "(https://learn.microsoft.com/en-us/cli/azure/sig/image-definition)\n",
            "- [9] [Reading the pwntools source](https://docs.pwntools.com/en/stable/)\n",
            "- [8] [medium.com - Managing Branches](https://medium.com/managing-branches)\n",
            "- [7] [Managing protected branches](https://docs.github.com/managing-protected-branches)\n",
        )
        with patch.object(segment_translator, "_name_statistics", empty):
            for source in accepted:
                segment = next(s for s in plan_page(source).segments if re.search(r"[A-Za-z]{3}", s.masked))
                self.assertEqual(validate_segment(segment, segment.masked, "es"), (True, ""), source)
            for source in rejected:
                segment = next(s for s in plan_page(source).segments if re.search(r"[A-Za-z]{3}", s.masked))
                self.assertFalse(validate_segment(segment, segment.masked, "es")[0], source)

    def test_reviewed_names_stay_unchanged_only_where_they_are_names(self):
        # The 16 leaves that runs 47201127921 and 47197637792 rejected although
        # the translation correctly kept them.
        import segment_translator
        empty = (Counter(), Counter())
        accepted = (
            "**NVIDIA Merlin Transformers4Rec**\n",
            "**CVE-2020-13092** (joblib/pickle)\n",
            "Bettercap (net.probe.mdns)\n",
            "- [12] [Adafruit Feather nRF52840 Express](https://www.adafruit.com/product/4062)\n",
            "- [13] [Vim: usr_21.txt](https://vimhelp.org/usr_21.txt.html)\n",
            "- [1] [HackTheBox - Multimaster (IppSec)](https://www.youtube.com/watch?v=iwR746pfTEc)\n",
            "- [6] [rabbitmqadmin v2 (rabbitmqadmin-ng)](https://github.com/rabbitmq/rabbitmqadmin-ng)\n",
            "cups-browsed, libcupsfilters, libppd, cups-filters\n",
            "chrony / chronyc (UDP/323)\n",
            "Invoice Ninja ≤v5 (CVE-2024-55555)\n",
            "Microsoft Defender for Storage (`Malicious file uploaded to storage account`)\n",
            "Microsoft Defender for Storage (`Unusual deletion in a storage account`)\n",
            "JavaScript/TypeScript (npm, Yarn, pnpm)\n",
            "AMF (Flex / BlazeDS / ColdFusion)\n",
            "**Node.js (Express + Mongoose)**\n",
            "- [17] [blog.arkark.dev - 18 - Seccon En: Web Piyosay](https://blog.arkark.dev/2022/11/18/seccon-en/)\n",
            "- [2] [Oliver Lyak – SpoolFool: CVE-2022-21999](https://github.com/ly4k/SpoolFool)\n",
            "- [18] [systemd – timesyncd.conf](https://www.freedesktop.org/software/systemd/man/latest/timesyncd.conf.html)\n",
            "- [9] [Vulhub - Adobe ColdFusion CVE-2017-3066](https://github.com/vulhub/vulhub/tree/master/coldfusion/CVE-2017-3066)\n",
            "**Spring Boot (Jackson)**\n",
            "Yarn Berry (.yarnrc.yml)<sup>[[4]](#references)</sup>\n",
            "Java (Maven/Gradle)\n",
            "Python (pip / Poetry)\n",
            "**Scikit-learn** (Python)\n",
            "**ONNX / ONNX Runtime**\n",
            "**NVIDIA Triton Server**\n",
            "**NeMo / uni2TS / FlexTok (Hydra)**\n",
        )
        rejected = (
            "Bettercap can spoof the local network\n",
            "Use chrony to sync the clock\n",
            "Microsoft Defender for Storage detects malicious uploads\n",
            # The context words are missing, so these are English words.
            "Yarn, Wool, Cotton, Silk, Linen\n",
            "Express (Standard / Overnight delivery)\n",
            "Flex / Bend / Stretch / Twist\n",
            "pickle / jam / chutney / relish\n",
            # Bettercap is a reviewed name, but it is not the context of the others.
            "Yarn / Flex / Express / pickle / Bettercap\n",
            "Vim is an editor\n",
            "- [2] [Invoice Ninja exploitation guide](https://example.test/invoice-ninja)\n",
            "Oliver Lyak explains the attack\n",
            "systemd starts the services\n",
            "- [3] [Spring Boot security guide](https://example.test/spring)\n",
            "Java (build tools)\n",
            "Adobe (clay bricks)\n",
            "Poetry (verse / rhyme)\n",
            "Python (snake species)\n",
            "pip / seed / stone\n",
            "Hydra (a monster with many heads)\n",
            "Scikit-learn trains the model\n",
            "**ONNX Runtime (design risk)**\n",
        )
        with patch.object(segment_translator, "_name_statistics", empty):
            for source in accepted:
                segment = plan_page(source).segments[0]
                self.assertEqual(validate_segment(segment, segment.masked, "es"), (True, ""), source)
            for source in rejected:
                segment = plan_page(source).segments[0]
                self.assertFalse(validate_segment(segment, segment.masked, "es")[0], source)

    def test_space_before_an_outer_closing_tag_moves_outside_both_tags(self):
        # The model often writes "<i1>firmado</i1> </b0>"; "* **" cannot close the bold.
        source = "The tool brings its **own vulnerable but *signed* driver** and abuses it.\n"
        segment = plan_page(source).segments[0]
        candidate = restore_tag_boundary_spaces(
            segment, "La herramienta trae su <b0>propio controlador vulnerable pero <i1>firmado</i1> </b0> y lo abusa.")
        self.assertEqual(validate_segment(segment, candidate, "es"), (True, ""))
        self.assertEqual(render_translated_segment(segment, candidate),
                         "La herramienta trae su **propio controlador vulnerable pero *firmado*** y lo abusa.")

    def test_technical_english_words_in_chinese_are_allowed(self):
        source = "Read every secret stored in the vault."
        segment = plan_page(source).segments[0]
        self.assertEqual(validate_segment(segment, "存储在 vault 中的每个 secret 都可读取。", "zh"), (True, ""))

    def test_short_shared_phrase_in_spanish_is_allowed(self):
        source = "The attacker can use the vault to read every secret stored in the account."
        segment = plan_page(source).segments[0]
        candidate = "El atacante puede usar the vault para leer cada secret guardado en la cuenta."
        self.assertEqual(validate_segment(segment, candidate, "es"), (True, ""))

    def test_unformatted_cli_command_is_not_copied_prose(self):
        source = (
            "Recorded in the Entra ID audit logs as 'Update application - Certificates and secrets management' "
            "on the target application, not the Azure Activity Log. "
            "(az ad app credential reset --append avoids overwriting existing creds.)"
        )
        segment = plan_page(source).segments[0]
        translated = (
            "记录在目标应用的 Entra ID 审核日志中，事件为“更新应用程序 - 证书和机密管理”，而非 Azure 活动日志。"
            "（az ad app credential reset --append 可避免覆盖现有凭据。）"
        )
        self.assertEqual(validate_segment(segment, translated, "zh"), (True, ""))

    def test_cli_prefix_does_not_hide_english_prose(self):
        source = "Use az to read every secret in the vault and pivot to other subscriptions."
        segment = plan_page(source).segments[0]
        candidate = "使用 az to read every secret in the vault 来访问其他订阅。"
        self.assertEqual(validate_segment(segment, candidate, "zh"), (False, "English phrase copied"))

    def test_retry_targets_only_the_failed_segment(self):
        source = "## First heading\n\nSecond paragraph with `protected` code.\n"
        plan = plan_page(source)
        target = next(item for item in plan.segments if "protected" in item.original)

        def transform(ident, text, attempt):
            if ident == target.ident and attempt == 1:
                return text.replace("__HTC_SEG_P_0000__", "")
            return text.replace("First", "Erste").replace("Second paragraph", "Zweiter Absatz")

        completions = FakeCompletions(transform)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, stats = translate_page(source, "de", "test-model", client)
        self.assertEqual(completions.calls, [[item.ident for item in plan.segments], [target.ident]])
        self.assertEqual(stats, {"segments": len(plan.segments), "retried": 1, "degraded_to_plain": 0,
                                 "cache_hits": 0, "reviewed_copies": 0, "failed_copy_reviews": 0,
                                 "bare_space_splits": 0})
        self.assertIn("`protected`", output)
        self.assertEqual(markdown_problems(source, output), [])

    def test_failed_segment_never_returns_english_source(self):
        source = "The **first** value and the `second` value.\n"
        segment = plan_page(source).segments[0]
        markers = segment.placeholders
        self.assertGreaterEqual(len(markers), 3)
        swapped = segment.masked.replace(markers[0], "TEMP", 1).replace(markers[1], markers[0], 1).replace("TEMP", markers[1], 1)
        completions = FakeCompletions(lambda _ident, _text, _attempt: swapped)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        with self.assertRaises(RuntimeError):
            translate_page(source, "de", "test-model", client)

    def test_unchanged_short_heading_gets_one_batched_review(self):
        source = "## Defensive guidance\n\n## Flutter\n\nThe attacker reads the token.\n"
        def transform(_ident, text, attempt):
            if attempt == 1:
                return text.replace("The attacker reads the token.", "El atacante lee el token.")
            return text.replace("Defensive guidance", "Guía defensiva")
        completions = FakeCompletions(transform)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        updates = {}
        output, stats = translate_page(source, "es", "test-model", client, pending_updates=updates)
        self.assertEqual(output, "## Guía defensiva\n\n## Flutter\n\nEl atacante lee el token.\n")
        self.assertEqual(len(completions.calls), 2)
        self.assertEqual(len(completions.calls[1]), 2)
        self.assertIn("came back unchanged", completions.requests[1]["messages"][-2]["content"])
        self.assertEqual(stats["reviewed_copies"], 2)
        self.assertIn("Guía defensiva", updates.values())

    def test_failed_copy_review_keeps_the_valid_copy(self):
        source = "## Defensive guidance\n"
        completions = FakeCompletions(lambda _ident, text, attempt: text if attempt == 1 else "<b9>x</b9>")
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, _stats = translate_page(source, "es", "test-model", client)
        self.assertEqual(output, source)

    def test_review_api_error_keeps_the_valid_copy(self):
        # The client is passed in, so the test builds errors shaped like the
        # openai package's own classes instead of importing openai.
        api_error = type("APIConnectionError", (Exception,), {"__module__": "openai._exceptions"})
        rate_limit = type("RateLimitError", (Exception,), {"__module__": "openai._exceptions"})
        source = "## Defensive guidance\n\nThe attacker reads the token.\n"
        for error in (api_error("Connection error."), rate_limit("429 Too Many Requests"),
                      ConnectionError("reset by peer"), TimeoutError("timed out")):
            with self.subTest(error=type(error).__name__):
                completions = FakeCompletions(lambda _ident, text, _attempt: text.replace(
                    "The attacker reads the token.", "El atacante lee el token."))
                first = completions.create
                def create(**kwargs):
                    if completions.calls:
                        raise error
                    return first(**kwargs)
                client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
                updates = {}
                with contextlib.redirect_stdout(io.StringIO()) as printed:
                    output, stats = translate_page(source, "es", "test-model", client, pending_updates=updates)
                self.assertEqual(output, "## Defensive guidance\n\nEl atacante lee el token.\n")
                self.assertEqual((stats["reviewed_copies"], stats["failed_copy_reviews"]), (1, 1))
                self.assertIn("::warning::Unchanged-copy review failed", printed.getvalue())
                self.assertIn(type(error).__name__, printed.getvalue())
                # The first-pass copy stays cached; the next run reviews the cache hit.
                self.assertIn("Defensive guidance", updates.values())

    def test_review_programming_error_is_not_hidden(self):
        source = "## Defensive guidance\n"
        completions = FakeCompletions(lambda _ident, text, _attempt: text)
        first = completions.create
        def create(**kwargs):
            if completions.calls:
                raise TypeError("bug in the review request")
            return first(**kwargs)
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        with self.assertRaises(TypeError):
            translate_page(source, "es", "test-model", client)

    def test_unchanged_short_table_value_is_reviewed(self):
        # Live Hindi Cloud failure: the short table value "Management (write)"
        # came back unchanged, passed the 3-word copy check, and was then
        # rejected as copied English in the rendered page.
        source = ("| Permission | Access |\n| --- | --- |\n"
                  "| `Microsoft.Web/sites/write` | Management (write) |\n")
        plan = plan_page(source)
        value = next(segment for segment in plan.segments if "Management" in segment.original)
        self.assertEqual(value.original, "Management (write)")
        def transform(_ident, text, attempt):
            text = text.replace("Permission", "अनुमति").replace("Access", "पहुंच")
            return text if attempt == 1 else text.replace("Management (write)", "प्रबंधन (लेखन)")
        completions = FakeCompletions(transform)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, stats = translate_page(source, "hi", "test-model", client)
        self.assertEqual(completions.calls[1], [value.ident])
        self.assertEqual(stats["reviewed_copies"], 1)
        self.assertEqual(output, ("| अनुमति | पहुंच |\n| --- | --- |\n"
                                  "| `Microsoft.Web/sites/write` | प्रबंधन (लेखन) |\n"))

    def test_cached_unchanged_heading_is_reviewed(self):
        source = "## Race timeline\n"
        segment = plan_page(source).segments[0]
        memory = TranslationMemory({segment_cache_key(segment): segment.masked})
        completions = FakeCompletions(lambda _ident, text, _attempt: text.replace("Race timeline", "Cronología de la carrera"))
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, stats = translate_page(source, "es", "test-model", client, memory=memory)
        self.assertEqual(output, "## Cronología de la carrera\n")
        self.assertEqual((stats["cache_hits"], stats["reviewed_copies"]), (1, 1))

    def test_code_and_technical_atoms_are_not_reviewed(self):
        source = ("## CAP_KILL\n\n## `/etc/passwd` 0x41414141\n\n- `whoami` (GET /api/v1/users)\n\n"
                  "The attacker reads the token.\n")
        completions = FakeCompletions(
            lambda _ident, text, _attempt: text.replace("The attacker reads the token.", "攻撃者はトークンを読み取ります。"))
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        _output, stats = translate_page(source, "ja", "test-model", client)
        self.assertEqual((len(completions.calls), stats["reviewed_copies"]), (1, 0))

    def test_plain_formatting_retry_recovers_a_leaf(self):
        source = "The **first** value.\n"
        def transform(_ident, text, attempt):
            if attempt <= 3:
                return text.replace("__HTC_SEG_P_0000__", "")
            return text.replace("The", "Der").replace("first", "erste").replace("value", "Wert")
        completions = FakeCompletions(transform)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, stats = translate_page(source, "de", "test-model", client)
        self.assertIn("Der **erste** Wert", output)
        self.assertEqual(stats["degraded_to_plain"], 1)

    def test_json_schema_falls_back_when_unsupported(self):
        completions = FakeCompletions(lambda _ident, text, _attempt: text.replace("Hello", "Hallo"), reject_schema=True)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, stats = translate_page("# Hello\n", "de", "old-model", client)
        self.assertEqual(output, "# Hallo\n")
        self.assertEqual(stats["degraded_to_plain"], 0)

    def test_bad_batch_recovers_each_leaf(self):
        completions = FakeCompletions(
            lambda _ident, text, _attempt: text.replace("Hello", "Hallo").replace("World", "Welt"),
            break_first_batch=True,
        )
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, stats = translate_page("# Hello\n\nWorld is here.\n", "de", "test-model", client)
        self.assertIn("# Hallo", output)
        self.assertIn("Welt is here", output)
        self.assertEqual(stats["retried"], 2)
        self.assertEqual(stats["degraded_to_plain"], 0)

    def test_details_body_skips_code_fence(self):
        source = "<details>\n<summary>Show explanation</summary>\n\nThis explains the example.\n\n```bash\necho hello\n```\n</details>\n"
        plan = plan_page(source)
        self.assertTrue(any("This explains" in item.original for item in plan.segments))
        self.assertFalse(any("echo hello" in item.original for item in plan.segments))

    def test_ref_block_is_byte_identical(self):
        source = "# Guide\n\n{{#ref}}\n../english-target.md\n{{#endref}}\n\nAn explanation follows.\n"
        plan = plan_page(source)
        self.assertFalse(any("english-target" in item.original for item in plan.segments))
        output, _ = plan.assemble({item.ident: item.original.replace("explanation", "Erklärung")
                                   for item in plan.segments})
        self.assertIn("{{#ref}}\n../english-target.md\n{{#endref}}", output)

    def test_code_identifier_with_only_product_name_is_not_prose(self):
        source = "`v1.compute.routers.insert` (Cloud Router / NAT)\n"
        self.assertEqual(plan_page(source).segments, ())
        self.assertEqual(len(plan_page("Read `v1.compute.routers.insert` before continuing.\n").segments), 1)

    def test_directive_sharing_inline_block_does_not_hide_prose(self):
        source = (
            '{{#tab name="Record"}}\nRecord a short video and save it locally.\n\n'
            'Note: {{#ref}}\n../guide.md\n{{#endref}} Read the next guide.\n'
        )
        plan = plan_page(source)
        self.assertTrue(any("Record a short video" in item.original for item in plan.segments))
        self.assertTrue(any("Read the next guide" in item.original for item in plan.segments))
        self.assertTrue(all("../guide.md" not in item.masked for item in plan.segments))
        output, _ = plan.assemble({item.ident: item.original for item in plan.segments})
        self.assertEqual(output, source)

    def test_references_heading_is_reserved_for_footer_localization(self):
        source = "# Guide\n\n## References\n\n- [1] [A useful reference](https://example.test/a)\n"
        plan = plan_page(source)
        self.assertFalse(any(item.original == "References" for item in plan.segments))
        self.assertTrue(any("A useful reference" in item.original for item in plan.segments))

    def test_callout_kind_is_protected(self):
        source = "> [!CAUTION]\n> Read the warning.\n"
        plan = plan_page(source)
        callout = next(item for item in plan.segments if "CAUTION" in item.original)
        self.assertNotIn("CAUTION", callout.masked)
        self.assertNotIn("<soft", callout.masked)
        self.assertEqual(unmask_inline(callout, callout.masked), callout.original)

    def test_paired_tags_cover_formatting_links_and_images(self):
        source = "snake_case **bold** *italic* ~~strike~~ [the link](https://one.test) ![alt](img.png)"
        tagged, _protected, _pairs, _soft = tag_inline(source)
        self.assertIn("snake_case", tagged)
        for kind in ("b", "i", "s", "a", "img"):
            self.assertRegex(tagged, fr"<{kind}[0-9]+>.*?</{kind}[0-9]+>")
        segment = plan_page(source).segments[0]
        self.assertTrue(segment.tagged)
        self.assertEqual(unmask_inline(segment, segment.masked), source)

    def test_malformed_paired_tag_nesting_is_rejected(self):
        segment = plan_page("**bold and *italic* text**").segments[0]
        assert segment.tagged
        malformed = segment.masked.replace("</i1>", "TEMP", 1).replace("</b0>", "</i1>", 1).replace("TEMP", "</b0>", 1)
        with self.assertRaises(ValueError):
            unmask_inline(segment, malformed)

    def test_single_token_technical_reference_title_may_remain_exact(self):
        source = "- [8] [gcp-workstations-containerEscapeScript](https://example.test/script)\n"
        segment = plan_page(source).segments[0]
        from segment_translator import validate_segment
        self.assertTrue(validate_segment(segment, segment.masked, "tr")[0])

    def test_cited_challenge_name_may_remain_exact_but_english_titles_may_not(self):
        # Main pt run 47118702099 rejected this kept-verbatim citation three
        # times as "English prose copied"; every published edition keeps it.
        from segment_translator import validate_segment
        kept = (
            "- [5] [guyinatuxedo - asis17 marymorton](https://guyinatuxedo.github.io/14-ret_2_system/asis17_marymorton/index.html)\n",
            "- [3] [cve.mitre.org - cve-2012-1823](https://cve.mitre.org/cgi-bin/cvename.cgi?name=cve-2012-1823)\n",
        )
        for source in kept:
            segment = plan_page(source).segments[0]
            for language in ("pt", "ja"):
                self.assertTrue(validate_segment(segment, segment.masked, language)[0], (source, language))
        translatable = (
            "- [1] [Managing protected branches](https://docs.github.com/managing-protected-branches)\n",
            "- [2] [heap exploitation tutorial](https://example.test/heap-exploitation-tutorial)\n",
            "- [3] [heap exploitation tutorial 2](https://example.test/heap-exploitation-tutorial-2)\n",
            "- [4] [guyinatuxedo - asis17 marymorton](https://example.test/writeups)\n",
            "- [5] [the asis17 challenge](https://example.test/the-asis17-challenge)\n",
        )
        for source in translatable:
            segment = plan_page(source).segments[0]
            self.assertEqual(validate_segment(segment, segment.masked, "pt"), (False, "English prose copied"), source)

    def test_command_reference_title_stays_exact(self):
        source = "- [9] [gcloud workstations configs create](https://example.test/gcloud)\n"
        self.assertEqual(plan_page(source).segments, ())

    def test_legacy_microsoft_net_command_citation(self):
        url = ("https://learn.microsoft.com/en-us/previous-versions/windows/it-pro/"
               "windows-server-2012-r2-and-2012/cc725622(v=ws.11)")
        source = f"[7] [Microsoft Learn - Net localgroup]({url})"
        segment = plan_page(source).segments[0]
        for language in ("af", "es", "ja"):
            self.assertEqual(validate_segment(segment, segment.masked, language), (True, ""))
        completions = FakeCompletions(lambda _ident, text, _attempt: text)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, stats = translate_page(source, "af", "test-model", client)
        self.assertEqual(output, source)
        self.assertEqual(stats["retried"], 0)
        for label in ("Microsoft Learn - Net localgroup security guide",
                      "Microsoft Learn - Managing local groups"):
            prose = plan_page(f"[7] [{label}]({url})").segments[0]
            self.assertEqual(validate_segment(prose, prose.masked, "af"),
                             (False, "English prose copied"))
        other = plan_page("[7] [Microsoft Learn - Net localgroup](https://example.test/a)").segments[0]
        self.assertEqual(validate_segment(other, other.masked, "af"), (False, "English prose copied"))

    def test_bare_technical_identifier_is_not_sent_as_english_prose(self):
        self.assertEqual(plan_page("roles/iam.serviceAccountTokenCreator\n").segments, ())
        self.assertEqual(plan_page("compute.instances.get\n").segments, ())
        self.assertTrue(plan_page("Metadata access\n").segments)

    def test_unchanged_technical_literals_are_validated_without_skipping_prose(self):
        technical = (
            '**system("ls");**\\\n**`ls`;**\\\n**shell_exec("ls");**',
            'director.lastName==Nolan;year=ge=2000;year=lt=2010',
            '[19] [fl0mb/HTTP2-CONNECT-Tunnel](https://github.com/fl0mb/HTTP2-CONNECT-Tunnel)\n'
            '{{#include ../../banners/hacktricks-training.md}}',
            '[10] [MDN: image-set()](https://developer.mozilla.org/en-US/docs/Web/CSS/image/image-set)',
            'NetNTLMv1 / NetNTLMv1+ESS',
        )
        for source in technical:
            with self.subTest(source=source[:60]):
                segment = plan_page(source).segments[0]
                self.assertEqual(validate_segment(segment, segment.masked, 'ja'), (True, ''))
        prose = (
            '[Exfiltration](x.md)',
            'Remediation(s)',
            '[1] [CSP/WAF](u) - this article explains how attackers abuse the parser',
            '[1] [Google Cloud / Mandiant: Zero-Day Exploitation of Vulnerability](u)',
            'Note(this is english prose explaining the attack)\nfoo();',
            'launchd Boot Tasks',
            'DO NOT USE THIS IN PRODUCTION',
            'WARNING THIS WILL DELETE ALL DATA',
            'Use ls to list files',
            'CSP Violation/Detection',
        )
        for source in prose:
            with self.subTest(source=source[:60]):
                segment = plan_page(source).segments[0]
                self.assertFalse(technical_literal_copy(segment))
                if source in prose[2:]:
                    self.assertEqual(validate_segment(segment, segment.masked, 'ja')[0], False)

    def test_unchanged_linked_tool_name_list_is_accepted(self):
        # Korean runs 47042413806 and 47045103582 rejected the CMS scanner list in
        # network-services-pentesting/pentesting-web/README.md as "English prose
        # copied", although every retry correctly kept the tool names unchanged.
        source = (
            "[**Clusterd**](https://github.com/hatRiot/clusterd)**:** [**JBoss**](jboss.md)**, ColdFusion, WebLogic,** [**Tomcat**](tomcat/index.html)**, Railo, Axis2, Glassfish**\\\n"
            "[**CMSScan**](https://github.com/ajinabraham/CMSScan): [**WordPress**](wordpress.md), [**Drupal**](drupal/index.html), **Joomla**, **vBulletin** websites for Security issues. (GUI)\\\n"
            "[**VulnX**](https://github.com/anouarbensaad/vulnx)**:** [**Joomla**](joomla.md)**,** [**Wordpress**](wordpress.md)**,** [**Drupal**](drupal/index.html)**, PrestaShop, Opencart**\\\n"
            "**CMSMap**: [**(W)ordpress**](wordpress.md)**,** [**(J)oomla**](joomla.md)**,** [**(D)rupal**](drupal/index.html) **or** [**(M)oodle**](moodle.md)\\\n"
            "[**droopscan**](https://github.com/droope/droopescan)**:** [**Drupal**](drupal/index.html)**,** [**Joomla**](joomla.md)**,** [**Moodle**](moodle.md)**, Silverstripe,** [**Wordpress**](wordpress.md)\n"
            "\n"
            "[**PrivescCheck**](https://github.com/itm4n/PrivescCheck)\\\n"
            "[**PowerSploit-Privesc(PowerUP)**](https://github.com/PowerShellMafia/PowerSploit)\n"
        )
        segments = plan_page(source).segments
        needs_translation = ("websites for Security issues", " **or** ")
        for segment in segments:
            with self.subTest(source=segment.original[:60]):
                copied = validate_segment(segment, segment.masked, 'ko')
                if any(text in segment.original for text in needs_translation):
                    self.assertEqual(copied, (False, 'English prose copied'))
                else:
                    self.assertEqual(copied, (True, ''))
        self.assertTrue(any("Clusterd" in segment.original for segment in segments))

    def test_copied_english_words_in_a_linked_list_are_still_rejected(self):
        for source in (
            "**Tools:** [Enumeration](a.md), Exploitation, Persistence\n",
            "[Enumeration](a.md)**, Exploitation, Persistence**\n",
            "[**Basic**](a.md)**, Information, Usage**\n",
            "[**Scanner**](a.md): Web Cache, Poisoning\n",
            "[**Clusterd**](https://github.com/hatRiot/clusterd): websites for Security issues\n",
            "[Railo](a.md) is used by Tomcat\n",
            "**Railo**, **Glassfish**, **Opencart**\n",
        ):
            with self.subTest(source=source[:60]):
                segment = plan_page(source).segments[0]
                self.assertEqual(validate_segment(segment, segment.masked, 'ko'),
                                 (False, 'English prose copied'))

    def test_soft_break_can_be_replaced_with_space(self):
        source = "The first line\ncontinues on the second line.\n"
        segment = plan_page(source).segments[0]
        self.assertIn("<soft", segment.masked)
        without_break = re.sub(r"<soft[0-9]+/>", " ", segment.masked)
        self.assertNotIn("\n", unmask_inline(segment, without_break))
        self.assertEqual(unmask_inline(segment, segment.masked), segment.original)

    def test_terminal_protected_hardbreak_does_not_add_a_blank_line(self):
        source = '  - As noted in [this writeup](https://example.test/a):\\\n    “_A quoted sentence_”'
        segment = plan_page(source).segments[0]
        self.assertIn('\\\n    ', segment.original)
        self.assertEqual(unmask_inline(segment, normalize_edge_whitespace(segment, segment.masked)),
                         segment.original)

    def test_translation_memory_reuses_valid_segments_and_misses_after_edit(self):
        memory = TranslationMemory()
        completions = FakeCompletions(lambda _ident, text, _attempt: text.replace("Hello", "Hallo").replace("World", "Welt").replace("is here", "ist hier"))
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        source = "# Hello\n\nWorld is here.\n"
        updates = {}
        _output, first = translate_page(source, "de", "test-model", client, memory=memory, pending_updates=updates)
        self.assertEqual(first["cache_hits"], 0)
        memory.record_updates(updates)
        serialized = memory.to_jsonl()
        restored = TranslationMemory.from_jsonl(serialized)
        calls = len(completions.calls)
        _output, second = translate_page(source, "de", "test-model", client, memory=restored)
        self.assertEqual(second["cache_hits"], 2)
        self.assertEqual(len(completions.calls), calls)
        _output, edited = translate_page(source.replace("World", "Planet"), "de", "test-model", client, memory=restored)
        self.assertEqual(edited["cache_hits"], 1)

    def test_link_and_image_destination_edits_reuse_translated_prose(self):
        source = "Read [the guide](docs/old.md) and ![the diagram](img/old.png) before starting.\n"
        changed = source.replace("docs/old.md", "docs/new.md").replace("img/old.png", "img/new.png")
        first_segment = plan_page(source).segments[0]
        second_segment = plan_page(changed).segments[0]
        self.assertEqual(segment_cache_key(first_segment), segment_cache_key(second_segment))
        completions = FakeCompletions(
            lambda _ident, text, _attempt: text.replace("Read", "Lies")
            .replace("the guide", "die Anleitung").replace("the diagram", "das Diagramm")
            .replace("and", "und").replace("before starting", "vor dem Start")
        )
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        memory = TranslationMemory()
        updates = {}
        translate_page(source, "de", "test-model", client, memory=memory, pending_updates=updates)
        memory.record_updates(updates)
        calls = len(completions.calls)
        output, stats = translate_page(changed, "de", "test-model", client, memory=memory)
        self.assertEqual(stats["cache_hits"], 1)
        self.assertEqual(len(completions.calls), calls)
        self.assertIn("[die Anleitung](docs/new.md)", output)
        self.assertIn("![das Diagramm](img/new.png)", output)

    def test_invalid_cached_entry_is_retranslated(self):
        segment = plan_page("# Hello world\n").segments[0]
        memory = TranslationMemory({segment_cache_key(segment): "broken <x999/>"})
        completions = FakeCompletions(lambda _ident, text, _attempt: text.replace("Hello", "Hallo").replace("world", "Welt"))
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        _output, stats = translate_page("# Hello world\n", "de", "test-model", client, memory=memory)
        self.assertEqual(stats["cache_hits"], 0)
        self.assertEqual(len(completions.calls), 1)

    def test_translation_memory_gzip_skips_corrupt_rows_and_prunes_stale_keys(self):
        first = plan_page("# Hello world\n").segments[0]
        second = plan_page("# Another heading\n").segments[0]
        first_key, second_key = segment_cache_key(first), segment_cache_key(second)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "memory.jsonl.gz")
            memory = TranslationMemory.from_jsonl(
                '{"key":"' + first_key + '","text":"Hallo Welt"}\n'
                '{bad json}\n'
                '{"key":"' + second_key + '","text":"Andere Überschrift"}\n'
            )
            self.assertEqual(len(memory.rows), 2)
            self.assertEqual(memory.prune_to_keys({first_key}), 1)
            memory.to_gzip_file(path)
            self.assertEqual(TranslationMemory.from_gzip_file(path).rows, {first_key: "Hallo Welt"})
            self.assertEqual(TranslationMemory.from_gzip_file(Path(directory, "absent.gz")).rows, {})

    def test_translated_step_label_cannot_turn_into_list(self):
        segment = plan_page("### Step 1: Check Docker socket\n").segments[0]
        candidate = escape_new_block_marker(segment, "1. Adım: Docker soketini kontrol edin")
        self.assertEqual(candidate, "1\\. Adım: Docker soketini kontrol edin")
        from segment_translator import validate_segment
        self.assertTrue(validate_segment(segment, candidate, "tr")[0])

    def test_cjk_retry_receives_validation_feedback(self):
        completions = FakeCompletions(
            lambda _ident, text, attempt: text if attempt == 1 else text.replace("Hello wonderful world", "你好，精彩世界")
        )
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, stats = translate_page("# Hello wonderful world\n", "zh", "gpt-6-luna", client)
        self.assertIn("你好", output)
        self.assertEqual(stats["retried"], 1)
        self.assertEqual(completions.requests[0]["reasoning_effort"], "none")
        self.assertEqual(completions.requests[1]["reasoning_effort"], "low")
        self.assertIn("previous translation failed", completions.requests[1]["messages"][1]["content"])

    def test_luna_exhausts_none_low_medium_without_plain_fallback(self):
        completions = FakeCompletions(lambda _ident, text, _attempt: text)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        with self.assertRaisesRegex(RuntimeError, "failed after targeted retries"):
            translate_page("# Hello wonderful world\n", "zh", "gpt-6-luna", client)
        self.assertEqual(
            [request["reasoning_effort"] for request in completions.requests],
            ["none", "low", "medium"],
        )

    def test_high_effort_recovers_missing_bold_pair(self):
        source = "The **other** detection catches missing telemetry."
        def transform(_ident, _text, attempt):
            return ("La <b0>otra</b0> detección detecta la falta de telemetría."
                    if attempt == 4 else "La otra detección detecta la falta de telemetría.")
        completions = FakeCompletions(transform)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, stats = translate_page(source, "es", "gpt-6-luna", client)
        self.assertIn("**otra**", output)
        self.assertEqual(stats["retried"], 3)
        self.assertEqual([request["reasoning_effort"] for request in completions.requests],
                         ["none", "low", "medium", "high"])

    def test_one_leaf_diagnostic_keeps_other_leaves_exact(self):
        source = "# Hello\n\nWorld is here.\n"
        completions = FakeCompletions(lambda _ident, text, _attempt: text.replace("Hello", "Hallo"))
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, stats = translate_page(source, "de", "test-model", client, only_segment="0000")
        self.assertEqual(output, "# Hallo\n\nWorld is here.\n")
        self.assertEqual(stats["segments"], 1)
        self.assertEqual(completions.calls, [["0000"]])

    def test_model_edge_whitespace_is_replaced_with_source_spacing(self):
        segment = plan_page("> Read the `tool` output.\n").segments[0]
        candidate = "  Lies die <c0>tool</c0> Ausgabe.  "
        normalized = normalize_edge_whitespace(segment, candidate)
        self.assertEqual(normalized, "Lies die <c0>tool</c0> Ausgabe.")
        self.assertEqual(unmask_inline(segment, normalized), "Lies die `tool` Ausgabe.")

    def test_source_space_after_bold_is_kept_for_cjk_text(self):
        segment = plan_page("**Scope caveat:** the default applies.\n").segments[0]
        candidate = segment.masked.replace("Scope caveat:", "范围说明：").replace("the default applies.", "默认生效。")
        repaired = restore_tag_boundary_spaces(segment, candidate)
        self.assertIn("</b0> 默认生效。", repaired)
        self.assertEqual(markdown_problems(segment.original, unmask_inline(segment, repaired)), [])

    def test_bare_less_than_in_prose_stays_translatable(self):
        for source, prose in (
            ("Poisoning <5% of preference labels is enough to bias the reward model."
             "<sup>[[1]](#references)</sup>\n", "of preference labels is enough"),
            ("- **App** (versions < 13.1.03.00): redirection leads to arbitrary file access."
             "<sup>[[1]](#references)</sup>\n", "redirection leads to arbitrary file access"),
            ("Reaches localhost in <3 seconds (for example, `iptables -d <attacker_ip> -j DROP`)"
             " shortly after the page loads.\n", "shortly after the page loads"),
            ("If a <= b and the limit is <= 1.4.6 then the check passes.\n", "then the check passes"),
        ):
            segments = plan_page(source).segments
            self.assertTrue(any(prose in segment.masked for segment in segments), source)
            self.assertFalse(any(prose in span for segment in segments for span in segment.protected), source)

    def test_real_inline_html_stays_protected(self):
        source = ("Press <kbd>Ctrl</kbd> then read <br> the <!-- note --> docs at <https://x.test/a>,"
                  " mail <a@b.test> and replace <attacker_ip> here.<sup>[[2]](#references)</sup>\n")
        protected = {span for segment in plan_page(source).segments for span in segment.protected}
        for literal in ("<kbd>", "</kbd>", "<br>", "<!-- note -->", "<https://x.test/a>", "<a@b.test>",
                        "<attacker_ip>", "<sup>[[2]](#references)</sup>"):
            self.assertIn(literal, protected)

    def test_long_leaf_splits_at_hard_breaks_without_dangling_words(self):
        source = (
            "First of all, wee need to distinguish between a Search and a Lookup.\\\n"
            "A **search** will use an URL like `ldap://localhost:389/o=JNDITutorial` to find the "
            "JNDITutorial object from an LDAP server and **retreive its attributes**.\\\n"
            "A **lookup** is meant for **naming services** as we want to get **whatever is bound to a name**.\n"
        )
        segments = plan_page(source).segments
        self.assertGreater(len(segments), 1)
        for segment in segments:
            # A leaf may end at a hard break, but never carry a fragment of the next line.
            for match in re.finditer(r"<x([0-9]+)/>", segment.masked):
                if segment.protected[int(match[1])].startswith("\\"):
                    tail = segment.masked[match.end():]
                    self.assertTrue(tail.strip() == "" or len(tail) > 40, segment.masked)

    def test_hard_break_split_keeps_continuation_indent_out_of_next_leaf(self):
        source = (
            "- **Check Integrations**\n"
            "  - It's highly probably that **integrations with other clouds or SaaS** are being used.\n"
            "    - For **integrations of the cloud you are auditing** with other platform you should notify "
            "**who has access to (ab)use that integration** and you should ask **how sensitive** is the "
            "action being performed.\\\n"
            "      For example, who can write in an AWS bucket where GCP is getting data from "
            "(ask how sensitive is the action in GCP treating that data).\n"
        )
        segments = plan_page(source).segments
        continuation = [segment for segment in segments if "For example" in segment.original]
        self.assertEqual(len(continuation), 1)
        # Four leading spaces would turn the standalone leaf into an indented code block.
        self.assertFalse(continuation[0].original.startswith("    "), continuation[0].original)
        translated = ("Por ejemplo, quién puede escribir en un bucket de AWS del que GCP obtiene datos "
                      "(pregunta qué tan sensible es la acción en GCP que trata esos datos).")
        self.assertEqual(validate_segment(continuation[0], translated, "es"), (True, ""))

    def test_reference_entry_title_must_stay_inside_its_link(self):
        # ES run 47077073187 moved "documentation" before the link, which only the
        # finished-page check caught; the segment retry must catch it instead.
        source = (
            "## References\n\n"
            "- [2] [GNU ld `-z pack-relative-relocs` / `DT_RELR` documentation](https://sourceware.org/binutils/docs/ld.html)\n"
        )
        segment = next(item for item in plan_page(source).segments if "GNU" in item.original)
        moved = segment.masked.replace(" documentation</a2>", "</a2>").replace("<a2>", "Documentación de <a2>")
        kept = segment.masked.replace(" documentation</a2>", "</a2>").replace("<a2>", "<a2>Documentación de ")
        valid, reason = validate_segment(segment, moved, "es")
        self.assertFalse(valid)
        self.assertIn("inside the link brackets", reason)
        self.assertEqual(validate_segment(segment, kept, "es"), (True, ""))

    def test_source_spaces_between_formatting_tags_are_kept(self):
        segment = plan_page("**Potential impact:** discloses **private data** to users.\n").segments[0]
        candidate = segment.masked.replace("Potential impact:", "想定される影響：")
        candidate = candidate.replace(" discloses ", "").replace("private data", "非公開データ")
        candidate = candidate.replace(" to users.", "が漏えいします。")
        repaired = restore_tag_boundary_spaces(segment, candidate)
        self.assertIn("</b0> <b2>", repaired)
        self.assertIn("</b2>が", repaired)
        self.assertEqual(markdown_problems(segment.original, unmask_inline(segment, repaired)), [])

    def test_cjk_after_bold_code_or_parenthesis_keeps_emphasis_rendered(self):
        cases = (
            ("**`Application`** type", "<b0><c1>Application</c1></b0>型"),
            ("**Template (MIG)** works", "<b0>模板（MIG）</b0>实现"),
            ("**Scope:** default", "<b0>范围：</b0>默认"),
        )
        for source, candidate in cases:
            with self.subTest(source=source):
                segment = plan_page(source).segments[0]
                repaired = restore_tag_boundary_spaces(segment, candidate)
                localized = unmask_inline(segment, repaired)
                self.assertEqual(markdown_problems(segment.original, localized), [])

    def test_cjk_letter_boundaries_and_punctuation_keep_native_spacing(self):
        source = "**Important** text and **[guide](docs/a.md)**.\n"
        segment = plan_page(source).segments[0]
        candidate = segment.masked.replace("Important", "重要").replace(" text and ", "的说明；阅读")
        candidate = candidate.replace("guide", "文档").replace(".", "。")
        repaired = restore_tag_boundary_spaces(segment, candidate)
        self.assertIn("</b0>的说明", repaired)
        self.assertIn("</b2>。", repaired)
        self.assertEqual(markdown_problems(segment.original, unmask_inline(segment, repaired)), [])


class RawHtmlImageAltTests(unittest.TestCase):
    # Main run 47107159177 rejected Hindi heap-memory-functions/unlink.md:
    # copied_reader_labels found the English alt below, which plan_page never
    # sent to the model because it is part of a raw HTML block.
    SOURCE = (
        "Intro text for the page.\n\n"
        '<figure><img src="../../../images/image (3) (1) (1) (1) (1) (1).png" alt="glibc unlink pointer-update diagram">'
        "<figcaption>Small-bin unlink pointer updates.</figcaption></figure>\n\n"
        "The attacker controls the pointers.\n"
    )
    HINDI = {
        "Intro text for the page.": "पृष्ठ का परिचय पाठ।",
        "glibc unlink pointer-update diagram": "glibc unlink पॉइंटर-अपडेट आरेख",
        "Small-bin unlink pointer updates.": "स्मॉल-बिन unlink पॉइंटर अपडेट।",
        "The attacker controls the pointers.": "हमलावर पॉइंटर को नियंत्रित करता है।",
    }

    def test_alt_is_a_leaf_and_src_stays_in_the_skeleton(self):
        plan = plan_page(self.SOURCE)
        alt = [segment for segment in plan.segments if segment.original == "glibc unlink pointer-update diagram"]
        self.assertEqual(len(alt), 1)
        self.assertEqual(alt[0].attribute_quote, '"')
        self.assertIn('<img src="../../../images/image (3) (1) (1) (1) (1) (1).png" alt="', plan.skeleton())

    def test_alt_is_translated_and_src_is_preserved_byte_for_byte(self):
        completions = FakeCompletions(lambda _ident, text, _attempt: self.HINDI[text])
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, _stats = translate_page(self.SOURCE, "hi", "test-model", client)
        self.assertIn('<figure><img src="../../../images/image (3) (1) (1) (1) (1) (1).png" '
                      'alt="glibc unlink पॉइंटर-अपडेट आरेख"><figcaption>', output)
        self.assertEqual(copied_reader_labels(self.SOURCE, output, "hi"), {})
        self.assertEqual(copied_reader_labels(self.SOURCE, self.SOURCE, "hi"), {"image_alternative_text": 1})

    def test_alt_translation_cannot_break_the_tag(self):
        segment = next(segment for segment in plan_page(self.SOURCE).segments if segment.attribute_quote)
        for candidate in ('glibc "unlink" आरेख', "glibc <b>unlink</b> आरेख", "glibc unlink\nआरेख"):
            with self.subTest(candidate=candidate):
                self.assertEqual(validate_segment(segment, candidate, "hi")[1], IMAGE_ALT_CHANGED)
        single = plan_page("<p><img src='a b.png' alt='A \"quoted\" pointer diagram'></p>\n").segments
        self.assertEqual([(item.original, item.attribute_quote) for item in single],
                         [('A "quoted" pointer diagram', "'")])
        self.assertEqual(validate_segment(single[0], "उद्धृत 'पॉइंटर' आरेख", "hi")[1], IMAGE_ALT_CHANGED)
        self.assertEqual(validate_segment(single[0], 'एक "उद्धृत" पॉइंटर आरेख', "hi"), (True, ""))

    def test_empty_url_and_code_alt_values_are_not_leaves(self):
        source = (
            '<figure><img src="a.png" alt=""><figcaption>Caption text here.</figcaption></figure>\n\n'
            '<figure><img src="b.png" alt="https://example.com/diagram.png"></figure>\n\n'
            '<pre><code>&lt;x&gt; <img src="c.png" alt="inside code block"></code></pre>\n'
        )
        self.assertEqual([segment.original for segment in plan_page(source).segments], ["Caption text here."])


if __name__ == "__main__":
    unittest.main()


class SpanishLeafTests(unittest.TestCase):
    # Rows taken from the AWS DRS/MGN page that the Italian translation memory
    # held in Spanish. Each row passed segment validation and the chapter was
    # rejected as Spanish prose on every retry.
    SOURCE = "The exported object is read from the attacker's own account (there is no event here)."
    SPANISH = "El objeto exportado se lee desde la propia cuenta del atacante (no hay ningún evento aquí)."
    LOCALIZED = {
        "it": "L'oggetto esportato viene letto dall'account dell'attaccante (qui non c'è alcun evento).",
        "pt": "O objeto exportado é lido a partir da própria conta do atacante (não há nenhum evento aqui).",
        "fr": "L'objet exporté est lu depuis le propre compte de l'attaquant (il n'y a aucun événement ici).",
    }

    def test_spanish_leaf_is_rejected_for_other_languages(self):
        segment = plan_page(self.SOURCE + "\n").segments[0]
        for language in ("it", "pt", "fr", "de", "hi"):
            self.assertEqual(validate_segment(segment, self.SPANISH, language), (False, SPANISH_LEAF), language)
        self.assertEqual(validate_segment(segment, self.SPANISH, "es"), (True, ""))

    def test_leaf_in_a_third_language_is_rejected(self):
        source = ("The audit trail shows that an operator opened a shell in a specific container, but not what "
                  "the operator did there, including reading the task role credentials from the metadata endpoint.")
        finnish = ("Kirjausketju näyttää, että operaattori avasi komentotulkin tietyssä säilössä, mutta ei sitä, "
                   "mitä operaattori siellä teki, mukaan lukien tehtäväroolin tunnistetietojen lukeminen "
                   "metatietojen päätepisteestä.")
        italian = ("Il registro di controllo mostra che un operatore ha aperto una shell in un container specifico, "
                   "ma non cosa abbia fatto lì, inclusa la lettura delle credenziali del ruolo dell'attività "
                   "dall'endpoint dei metadati.")
        segment = plan_page(source + "\n").segments[0]
        self.assertEqual(validate_segment(segment, finnish, "it"), (False, "wrong language"))
        self.assertEqual(validate_segment(segment, italian, "it"), (True, ""))

    def test_matching_languages_are_accepted(self):
        segment = plan_page(self.SOURCE + "\n").segments[0]
        for language, text in self.LOCALIZED.items():
            self.assertEqual(validate_segment(segment, text, language), (True, ""), language)

    def test_drs_spanish_rows_are_detected(self):
        rows = [
            "escribe el inventario de MGN (servidores de origen, aplicaciones, oleadas y su configuración) en un objeto del bucket.",
            "MGN también permite lanzar **instancias de prueba/cambio** desde los volúmenes replicados.",
            "**Impacto potencial:** exfiltración entre cuentas del inventario completo de migración de servidores "
            "(un mapa detallado de la flota del objetivo) y —mediante lanzamientos de prueba/cambio— el mismo acceso "
            "al disco completo de los servidores replicados que con DRS.",
            "se registra con el destino en CloudTrail: la señal es una exportación cuyo propietario del bucket es una cuenta externa.",
            "Alertar sobre la exportación a cualquier propietario de bucket ajeno a la organización.",
        ]
        for row in rows:
            self.assertTrue(spanish_leaf(row), row)
        for text in self.LOCALIZED.values():
            self.assertFalse(spanish_leaf(text), text)
        self.assertFalse(spanish_leaf("Usa el `--s3-bucket-owner`"))

    def test_cached_spanish_row_is_dropped(self):
        segment = plan_page(self.SOURCE + "\n").segments[0]
        memory = TranslationMemory({segment_cache_key(segment): self.SPANISH})
        self.assertIsNone(memory.get_valid(segment, "it"))
        memory = TranslationMemory({segment_cache_key(segment): self.LOCALIZED["it"]})
        self.assertEqual(memory.get_valid(segment, "it"), self.LOCALIZED["it"])


class ProtocolMessageLabelTests(unittest.TestCase):
    def test_kerberos_message_label_may_stay_unchanged(self):
        segment = plan_page("| **TGT / AS-REQ ↔ REP** | Proves the user to the KDC |\n|---|---|\n| a | b |\n").segments[0]
        self.assertEqual(segment.original, "**TGT / AS-REQ ↔ REP**")
        self.assertTrue(technical_literal_copy(segment))
        self.assertEqual(validate_segment(segment, segment.masked, "hi"), (True, ""))
        for label in ("**TGS-REQ / TGS-REP**", "**AS-REQ ↔ AS-REP**", "**KRB-ERROR**"):
            self.assertTrue(technical_literal_copy(plan_page(label + "\n").segments[0]), label)

    def test_hyphenated_english_words_still_need_translation(self):
        for label in ("**AS-IS**", "**TGT / AS-REQ ↔ REP explained**", "**READ-ONLY / WRITE-ONLY**"):
            segment = plan_page(label + "\n").segments[0]
            self.assertFalse(technical_literal_copy(segment), label)


class CodeLikeLeafCopyTests(unittest.TestCase):
    # Leaves rejected as "English prose copied" in main wave 47147961975
    # (uk/el stack-shellcode segment 0051, hi electron snapshot segment 0038).
    def test_register_assignment_and_command_line_may_stay_unchanged(self):
        for source in ("R9  = flProtect = PAGE_EXECUTE_READWRITE (0x40)",
                       'npx -y electron-mksnapshot@37.2.6 "/abs/path/to/payload.js"',
                       "sudo docker run --rm -it alpine sh",
                       "RDX = dwSize"):
            with self.subTest(source=source):
                segment = plan_page(source + "\n").segments[0]
                self.assertTrue(technical_literal_copy(segment))
                self.assertEqual(validate_segment(segment, segment.masked, "uk"), (True, ""))

    def test_prose_around_identifiers_and_flags_still_needs_translation(self):
        for source in ("curl -s is used to hide progress", "npm -g install of the tool",
                       "Set lpAddress to NULL", "iPhone backups contain data", "Use ls to list files"):
            with self.subTest(source=source):
                segment = plan_page(source + "\n").segments[0]
                self.assertFalse(technical_literal_copy(segment))
                self.assertFalse(validate_segment(segment, segment.masked, "uk")[0])


class TerminalHardBreakTests(unittest.TestCase):
    # hi local-cloud-storage segment 0022 in main wave 47147961975: a
    # verb-final translation moved the closing hard break mid-sentence.
    SOURCE = ("Intro sentence that is long enough to make this paragraph split at its hard break. " * 3
              + "In Windows, you can find the folder in `\\Users\\<username>\\Drive`\\\n"
              + "This folder contains a file called Sync_log.log that records everything the client does.\n")

    def test_moved_terminal_hard_break_returns_to_the_end(self):
        segment = next(s for s in plan_page(self.SOURCE).segments if "Windows" in s.original)
        self.assertTrue(segment.original.endswith("\\\n"))
        code, brk = re.findall(r"<x[0-9]+/>", segment.masked)[-2:]
        raw = f"Windows में, आप फ़ोल्डर {code}{brk} में पा सकते हैं"
        self.assertFalse(validate_segment(segment, raw, "hi")[0])
        fixed = restore_tag_boundary_spaces(segment, raw)
        self.assertEqual(fixed, f"Windows में, आप फ़ोल्डर {code} में पा सकते हैं{brk}")
        self.assertEqual(validate_segment(segment, fixed, "hi"), (True, ""))

    def test_inner_hard_break_is_not_moved(self):
        segment = plan_page("First line\\\nsecond line\n").segments[0]
        self.assertEqual(restore_tag_boundary_spaces(segment, segment.masked), segment.masked)

    def test_two_space_hard_break_before_a_continuation_line_is_kept(self):
        # Main wave 47228477842 rejected macos-perl-applications-injection.md in
        # ja and zh: the translation dropped the spaces before "<x9/>".
        source = ("- **`PERL5DB`** – when the interpreter is started with the **`-d`** flag, "
                  "the content of `PERL5DB` is executed as Perl code *inside* the debugger context.  \n"
                  "  If you can influence both the environment and the flags you can do this:\n")
        plan = plan_page(source)
        segment = next(s for s in plan.segments if "PERL5DB" in s.original)
        brk = re.search(r" {2}(<x[0-9]+/>)", segment.masked)[1]
        tags = re.findall(r"</?[a-z][0-9]+>", segment.masked)
        self.assertEqual(["<b0>", "<c1>", "</c1>", "</b0>", "<b3>", "<c4>", "</c4>", "</b3>", "<c6>", "</c6>",
                          "<i7>", "</i7>"], tags)
        raw = ("<b0><c1>PERL5DB</c1></b0> – インタープリターが <b3><c4>-d</c4></b3> フラグで起動されると、"
               f"<c6>PERL5DB</c6> の内容がデバッガーコンテキストの<i7>内部</i7>で Perl コードとして実行されます。{brk}"
               "環境とフラグの両方に影響を与えられる場合、次のようにできます：")
        fixed = restore_tag_boundary_spaces(segment, raw)
        self.assertIn("。  " + brk + "環境", fixed)
        page, _ = plan.assemble({s.ident: render_translated_segment(s, fixed) if s is segment else s.original
                                 for s in plan.segments})
        self.assertEqual([], markdown_problems(source, page, allow_inline_reorder=True))
        unfixed, _ = plan.assemble({s.ident: render_translated_segment(s, raw) if s is segment else s.original
                                    for s in plan.segments})
        self.assertIn("changed Markdown emphasis, strikethrough, or hard line breaks",
                      markdown_problems(source, unfixed, allow_inline_reorder=True))
        # Spaces the model kept are not doubled, and a newline without a hard break gets none.
        self.assertEqual(fixed, restore_tag_boundary_spaces(segment, fixed))
        plain = next(s for s in plan_page(source.replace("context.  \n", "context.\n")).segments
                     if "PERL5DB" in s.original)
        self.assertNotIn("  <x", restore_tag_boundary_spaces(plain, plain.masked.replace(". <x", ".<x")))


class IdentifierNameCopyTests(unittest.TestCase):
    # Leaves rejected as "English prose copied" in Cloud wave 47167492301 and
    # main wave 47167856580: they only name tools, cmdlets, modules or APIs.
    NAMES = (
        "[12] [New-AzAutomationSchedule (Az.Automation)](https://learn.microsoft.com/en-us/powershell/module/"
        "az.automation/new-azautomationschedule?view=azps-15.5.0)",
        "[**ROADtools**](https://github.com/dirkjanm/ROADtools) / ROADrecon / ROADtx",
        "[9] [OPENROWSET BULK (Transact-SQL)](https://learn.microsoft.com/en-us/sql/t-sql/functions/"
        "openrowset-bulk-transact-sql?preserve-view=true&view=sql-server-ver17)",
        "[7] [doctl serverless functions get](https://docs.digitalocean.com/reference/doctl/reference/"
        "serverless/functions/get/)",
        "[16] [Microsoft Learn - Get-AzLogicAppTriggerCallbackUrl (Az.LogicApp)](https://learn.microsoft.com/"
        "en-us/powershell/module/az.logicapp/get-azlogicapptriggercallbackurl?view=azps-15.3.0)",
        "[10] [Microsoft.DocumentDB mongoClusters 2024-03-01-preview](https://learn.microsoft.com/en-us/azure/"
        "templates/microsoft.documentdb/2024-03-01-preview/mongoclusters)",
        "[2] [x-google-backend / jwt_audience](https://docs.cloud.google.com/api-gateway/docs/get-started-cloud-run)",
        "[10] [AzureHound client/storage_accounts.go](https://github.com/SpecterOps/AzureHound/blob/main/client/"
        "storage_accounts.go)",
        "[10] [Impacket – dpapi.py](https://github.com/fortra/impacket)",
        "[21] [Microsoft – ICertRequest::Submit](https://learn.microsoft.com/en-us/windows/win32/api/certcli/"
        "nf-certcli-icertrequest-submit)",
        "RoguePotato, PrintSpoofer, SharpEfsPotato, GodPotato",
        "*ShellTorch* – **CVE-2023-43654**, **CVE-2022-1471**",
        "**CVE-2024-49019** – “EKUwu” / ESC15",
        "gnome-keyring-daemon",
        "**frida-ios-dump**",
    )
    PROSE = (
        "[9] [GKE audit logging](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/audit-logging)",
        "[1] [Workflows overview](https://docs.cloud.google.com/workflows/docs/overview)",
        "[3] [Abusing AzureHound](https://blog.example.com/abusing-azurehound)",
        "[11] [Secrets (GitHub Actions)](https://docs.github.com/en/actions/concepts/security/secrets)",
        "[28] [OpenVPN 2.7 manual](https://openvpn.net/community-docs/openvpn-2-7-manual.html)",
        "Microsoft Graph PowerShell",
        "CSP Violation/Detection",
        "Import/export of PostgreSQL",
        "read-only",
        "end-to-end",
        "Privilege Escalation",
        "kubectl is used to list pods",
    )

    def test_identifier_names_may_stay_unchanged(self):
        for source in self.NAMES:
            segment = plan_page(source + "\n").segments[0]
            self.assertTrue(identifier_name_copy(segment), source)
            self.assertEqual(validate_segment(segment, segment.masked, "es"), (True, ""), source)

    def test_english_titles_and_phrases_still_need_a_translation(self):
        for source in self.PROSE:
            segment = plan_page(source + "\n").segments[0]
            self.assertFalse(identifier_name_copy(segment), source)

    def test_identifier_token_shapes(self):
        for token in ("Get-MgGroup", "Az.Automation", "PostgreSQL/MySQL", "UDP/323", "Transact-SQL",
                      "avahi-browse", "SQL", "doctl"):
            self.assertTrue(identifier_token(token), token)
        for token in ("Learn", "Violation/Detection", "built-in", "out-of-band", "IT", "Follow-up"):
            self.assertFalse(identifier_token(token), token)


class WaveRejectShapeTests(unittest.TestCase):
    def test_literal_operands_and_model_labels(self):
        for source in ('dd if=input.txt of=output.txt bs=1 skip="$offset"',
                       'Nice Flo 12bit_433', 'Nice Flo 24bit_433'):
            segment = plan_page(source + "\n").segments[0]
            self.assertEqual(validate_segment(segment, segment.masked, "it"), (True, ""), source)
        for source in ("dd if=input.txt to copy the file", "dd if=input.txt note=details",
                       "Nice Flo 12bit_433 is the name of the device", "Nice weather today"):
            segment = plan_page(source + "\n").segments[0]
            self.assertFalse(validate_segment(segment, segment.masked, "it")[0], source)

    # Rejected leaves from main wave 47147961975.
    def test_bold_ending_in_ascii_symbol_before_hangul_particle_gets_a_space(self):
        source = ("On **glibc 2.32+**, if you finish with tcache poisoning, remember that "
                  "**safe-linking** protects the singly linked freelist pointer:\n")
        segment = plan_page(source).segments[0]
        raw = ("<b0>glibc 2.32+</b0>에서 tcache poisoning으로 마무리한다면, <b2>safe-linking</b2>이 "
               "단일 연결 프리리스트 포인터를 보호한다는 점을 기억하세요:")
        self.assertFalse(validate_segment(segment, raw, "ko")[0])
        fixed = restore_tag_boundary_spaces(segment, raw)
        self.assertIn("</b0> 에서", fixed)
        self.assertIn("</b2>이", fixed)
        self.assertEqual(validate_segment(segment, fixed, "ko"), (True, ""))

    def test_citation_title_that_spells_its_url_identifiers_may_stay_unchanged(self):
        segment = plan_page("[3] [Jonathan Salwan — ROPgadget](https://github.com/JonathanSalwan/ROPgadget)\n").segments[0]
        self.assertEqual(validate_segment(segment, segment.masked, "tr"), (True, ""))
        for title, url in (("Managing protected branches", "https://docs.github.com/x/managing-protected-branches"),
                           ("Exploitation — Tutorial", "https://x.com/Exploitation/Tutorial"),
                           ("Notes on the ROPgadget tool", "https://github.com/JonathanSalwan/ROPgadget")):
            self.assertFalse(url_identifier_title(title, url), title)

    def test_admin_command_name_in_a_citation_is_not_a_copied_phrase(self):
        source = ("[24] [Microsoft netsh interface portproxy command](https://learn.microsoft.com/en-us/"
                  "windows-server/administration/windows-commands/netsh-interface)\n")
        segment = plan_page(source).segments[0]
        label = re.search(r"<a([0-9]+)>", segment.masked)[1]
        translated = re.sub(r"<a[0-9]+>.*</a[0-9]+>", f"<a{label}>Microsoft команда netsh interface portproxy</a{label}>",
                            segment.masked)
        self.assertEqual(validate_segment(segment, translated, "sr"), (True, ""))
        self.assertFalse(validate_segment(segment, segment.masked, "sr")[0])
        prose = plan_page("Use netsh to open the firewall port for the service now and check it again\n").segments[0]
        self.assertFalse(validate_segment(prose, "Користите netsh to open the firewall port for the service", "sr")[0])

    def test_bold_absolute_path_may_stay_unchanged(self):
        segment = plan_page("**/etc/postfix/transport**\n").segments[0]
        self.assertTrue(technical_literal_copy(segment))
        self.assertEqual(validate_segment(segment, segment.masked, "es"), (True, ""))
        for source in ("Edit /etc/postfix/transport to route mail", "**/etc/passwd file**"):
            self.assertFalse(technical_literal_copy(plan_page(source + "\n").segments[0]), source)


class RawHtmlTableCellTests(unittest.TestCase):
    # Shape of the PCR table in aws-nitro-enum.md. Its cells were never
    # planned, so the Japanese chapter kept them in English and failed
    # chapter validation as copied prose.
    SOURCE = (
        "Intro text for the table.\n\n"
        '<table><thead><tr><th width="97">PCR</th><th>Description</th></tr></thead><tbody>'
        "<tr><td>PCR3</td><td>A contiguous measurement of the IAM role assigned to the parent instance.</td></tr>"
        "</tbody></table>\n\nAfter the table.\n"
    )

    def test_cells_become_segments(self):
        originals = [segment.original for segment in plan_page(self.SOURCE).segments]
        self.assertEqual(originals, ["Intro text for the table.", "PCR", "Description", "PCR3",
                                     "A contiguous measurement of the IAM role assigned to the parent instance.",
                                     "After the table."])

    def test_cells_are_translated_in_place(self):
        words = {"Intro text for the table.": "表の前の文章。", "Description": "説明",
                 "A contiguous measurement of the IAM role assigned to the parent instance.":
                     "親インスタンスに割り当てられた IAM ロールの連続した測定値。",
                 "After the table.": "表の後の文章。"}
        completions = FakeCompletions(lambda _ident, text, _attempt: words.get(text, text))
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, _stats = translate_page(self.SOURCE, "ja", "test-model", client)
        self.assertIn('<th width="97">PCR</th><th>説明</th>', output)
        self.assertIn("<td>PCR3</td><td>親インスタンスに割り当てられた IAM ロールの連続した測定値。</td>", output)
        self.assertNotIn("contiguous", output)

    def test_nested_cell_text_is_translated_and_markup_kept(self):
        # Shape of the groups table in gcp-basic-information/README.md.
        source = (
            "<table><tbody><tr><td><strong>Group</strong></td><td><strong>Function</strong></td></tr>"
            "<tr><td><strong><code>gcp-organization-admins</code></strong><br><em>(required for checklist)</em></td>"
            '<td>Managing policies, including <a href="https://cloud.google.com/org-policy">organization constraint policies</a>.</td></tr>'
            "<tr><td>\n<p>This prints the object.</p>\n<p><code>po $raw</code></p>\n</td><td><code>x/s</code></td></tr>"
            "</tbody></table>\n"
        )
        segments = plan_page(source).segments
        self.assertEqual([item.original for item in segments], [
            "<strong>Group</strong>", "<strong>Function</strong>",
            "<strong><code>gcp-organization-admins</code></strong><br><em>(required for checklist)</em>",
            'Managing policies, including <a href="https://cloud.google.com/org-policy">organization constraint policies</a>.',
            "<p>This prints the object.</p>\n<p><code>po $raw</code></p>",
        ])
        for segment in segments:
            self.assertTrue(segment.tagged)
            self.assertNotRegex(segment.masked, r"code|strong|https?:|<p>|<a ")
        words = {"Group": "Grupo", "Function": "Función", "(required for checklist)": "(obligatorio para la lista)",
                 "Managing policies, including ": "Gestión de políticas, incluidas ",
                 "organization constraint policies": "políticas de restricciones de la organización",
                 "This prints the object.": "Esto imprime el objeto."}
        def transform(_ident, text, _attempt):
            for english, spanish in words.items():
                text = text.replace(english, spanish)
            return text
        completions = FakeCompletions(transform)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, _stats = translate_page(source, "es", "test-model", client)
        expected = source
        for english, spanish in words.items():
            expected = expected.replace(english, spanish)
        self.assertEqual(output, expected)
        self.assertIn('<a href="https://cloud.google.com/org-policy">', output)
        self.assertIn("<code>gcp-organization-admins</code>", output)
        self.assertIn("<code>po $raw</code>", output)

    def test_cells_holding_a_nested_table_are_not_planned_whole(self):
        source = "<table><tr><td><table><tr><td>Inner text here</td></tr></table></td></tr></table>\n"
        self.assertEqual([item.original for item in plan_page(source).segments], ["Inner text here"])

    def test_cells_inside_code_are_not_planned(self):
        source = "<pre><code><table><tr><td>Keep this text</td></tr></table></code></pre>\n"
        self.assertEqual(plan_page(source).segments, ())

    def test_commented_out_cells_and_images_are_not_planned(self):
        source = ('<!-- <table><tr><td>Old row text</td></tr></table>\n<img src="a.png" alt="Old figure"> -->\n'
                  '<table><tr><td>Current row text</td></tr></table>\n')
        self.assertEqual([item.original for item in plan_page(source).segments], ["Current row text"])

    def test_image_alt_allows_spaces_around_equals(self):
        source = '<p><img src="a.png" alt = "Unlink figure" width="400"></p>\n'
        segments = plan_page(source).segments
        self.assertEqual([item.original for item in segments], ["Unlink figure"])
        words = {"Unlink figure": "Figura di unlink"}
        completions = FakeCompletions(lambda _ident, text, _attempt: words.get(text, text))
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, _stats = translate_page(source, "it", "test-model", client)
        self.assertEqual(output, source.replace("Unlink figure", "Figura di unlink"))

    def test_added_markup_in_a_cell_is_rejected(self):
        segment = next(item for item in plan_page(self.SOURCE).segments if item.original == "Description")
        self.assertFalse(validate_segment(segment, "<b>説明</b>", "ja")[0])

    def test_localized_placeholder_is_not_html(self):
        segment = plan_page("Replace <user> with the target name.\n").segments[0]
        candidate = segment.masked.replace("Replace", "Sustituye").replace("with the target name.", "por el nombre del objetivo.")
        self.assertEqual(validate_segment(segment, candidate.replace("<user>", "<usuario>"), "es"), (True, ""))

class RawHtmlTextElementTests(unittest.TestCase):
    # Cloud ja aws-nitro-enum.md failed chapter validation because the PCR
    # table is a raw HTML block whose cells were never sent to the model.
    TABLE = ('<table><thead><tr><th width="97">PCR</th><th>Description</th></tr></thead><tbody>'
             '<tr><td>PCR0</td><td>A contiguous measure of the contents of the image file.</td></tr>'
             '<tr><td><strong><code>process launch</code></strong></td><td>Start execution and stop at the '
             '<code>entry</code> point.</td></tr></tbody></table>\n')

    def originals(self, source):
        return [segment.original for segment in plan_page(source).segments]

    def test_table_cells_with_reader_words_are_leaves(self):
        self.assertEqual(self.originals(self.TABLE), [
            "PCR", "Description", "PCR0",
            "A contiguous measure of the contents of the image file.",
            "Start execution and stop at the <code>entry</code> point.",
        ])
        self.assertIn('<th width="97">__HTC_SEG_TEXT_0000__</th>', plan_page(self.TABLE).skeleton())

    def test_translated_cells_keep_the_table_markup(self):
        spanish = {
            "PCR": "PCR", "PCR0": "PCR0",
            "Description": "Descripción",
            "A contiguous measure of the contents of the image file.":
                "Una medida contigua del contenido del archivo de imagen.",
            "Start execution and stop at the <x0/> point.": "Inicia la ejecución y se detiene en el punto <x0/>.",
        }
        completions = FakeCompletions(lambda _ident, text, _attempt: spanish[text])
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, _stats = translate_page(self.TABLE, "es", "test-model", client)
        self.assertEqual(output, self.TABLE.replace(">Description<", ">Descripción<").replace(
            "A contiguous measure of the contents of the image file.",
            "Una medida contigua del contenido del archivo de imagen.").replace(
            "Start execution and stop at the <code>entry</code> point.",
            "Inicia la ejecución y se detiene en el punto <code>entry</code>."))

    def test_paragraph_cell_and_trailing_plain_line_are_leaves(self):
        # The multi-line cell is one leaf (its <p> tags are masked); the plain
        # line glued to </table> belongs to the same html_block.
        source = ("<table><tbody><tr><td><strong><code>po</code></strong></td><td>\n"
                  "<p>This prints the object referenced by the parameter.</p>\n"
                  "<p><code>po $raw</code></p>\n"
                  "</td></tr></tbody></table>\n"
                  "Use this list as a starting point and verify the configuration.\n")
        self.assertEqual(self.originals(source), [
            "<p>This prints the object referenced by the parameter.</p>\n<p><code>po $raw</code></p>",
            "Use this list as a starting point and verify the configuration.",
        ])

    def test_paragraphs_and_headings_nested_in_a_div_are_leaves(self):
        source = ('<div align="center">\n<h2 id="intro">Before you start</h2>\n'
                  "<p>This prints the object referenced by the parameter.</p>\n"
                  "<p><code>po $raw</code></p>\n</div>\n")
        self.assertEqual(self.originals(source), [
            "Before you start", "This prints the object referenced by the parameter."])

    def test_code_and_fenced_lines_in_html_blocks_are_not_leaves(self):
        source = ("<div>\n<pre><code>Show the current user and exit</code></pre>\n"
                  "<p><code>whoami</code></p>\n</div>\n\n"
                  "<details>\n<summary>True SQLi</summary>\n```\n-1 oR 1=1\nselect the admin user\n```\n</details>\n")
        self.assertEqual(self.originals(source), ["True SQLi"])


class WindowsPathAtomTests(unittest.TestCase):
    # Main spoofing-llmnr...md: each "\S", "\P" in a registry path was masked
    # alone, so the model saw "HKLM<x0/>OFTWARE<x1/>olicies" and ja was rejected.
    SOURCE = ("- GPO/registry configuration under HKLM\\SOFTWARE\\Policies\\Microsoft\\Windows\\WindowsUpdate "
              "and ...\\WindowsUpdate\\AU:\n\n"
              "Copy it to C:\\Windows\\Temp\\ as DOMAIN\\user from \\\\DC01\\share\\run.bat. Keep snake\\_case.\n")

    def test_each_path_is_one_atom(self):
        masked = [segment.masked for segment in plan_page(self.SOURCE).segments]
        self.assertEqual(masked, [
            "GPO/registry configuration under <x0/> and <x1/>:",
            "Copy it to <x0/> as <x1/> from <x2/>. Keep <x3/>.",
        ])

    def test_hard_break_backslash_stays_a_line_break(self):
        segment = plan_page("Copy it to C:\\Windows\\Temp\\\nthen run it.\n").segments[0]
        self.assertEqual(segment.masked, "Copy it to <x0/><x1/>then run it.")
        self.assertEqual(segment.protected[:2], ("C:\\Windows\\Temp", "\\\n"))

    def test_translated_paths_are_restored_verbatim(self):
        spanish = {
            "GPO/registry configuration under <x0/> and <x1/>:": "Configuración de GPO/registro en <x0/> y <x1/>:",
            "Copy it to <x0/> as <x1/> from <x2/>. Keep <x3/>.": "Cópialo en <x0/> como <x1/> desde <x2/>. Mantén <x3/>.",
        }
        completions = FakeCompletions(lambda _ident, text, _attempt: spanish[text])
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, _stats = translate_page(self.SOURCE, "es", "test-model", client)
        self.assertEqual(output, (
            "- Configuración de GPO/registro en HKLM\\SOFTWARE\\Policies\\Microsoft\\Windows\\WindowsUpdate "
            "y ...\\WindowsUpdate\\AU:\n\n"
            "Cópialo en C:\\Windows\\Temp\\ como DOMAIN\\user desde \\\\DC01\\share\\run.bat. Mantén snake\\_case.\n"))


class EmphasizedWindowsPathTests(unittest.TestCase):
    # Main windows-local-privilege-escalation README, ko segment 0413: the path
    # atoms swallowed the "_" delimiters, the Korean particle glued to the
    # closing "_" ("<x2/>의"), and the italics stopped rendering on every retry.
    SOURCE = "For example, for the path _C:\\Program Files\\Some Folder\\Service.exe_ Windows will try to execute:\n"

    def test_emphasis_delimiters_stay_outside_the_path_atoms(self):
        segment = plan_page(self.SOURCE).segments[0]
        self.assertEqual(segment.masked, "For example, for the path <i0><x1/></i0> Windows will try to execute:")
        self.assertEqual(segment.protected[1], "C:\\Program Files\\Some Folder\\Service.exe")

    def test_path_parts_may_end_with_an_underscore(self):
        # Underscores are valid at the end of file and directory names. Only
        # an italic opener before the path moves the final "_" out of the atom.
        cases = (
            ("Check C:\\Users\\some_user_\\config_ for leftovers.", "Check <x0/> for leftovers.",
             "C:\\Users\\some_user_\\config_"),
            ("The share \\\\DC01\\backup_\\data_ is readable.", "The share <x0/> is readable.",
             "\\\\DC01\\backup_\\data_"),
            ("Read C:\\temp\\__init__\\x for the module.", "Read <x0/> for the module.", "C:\\temp\\__init__\\x"),
            ("Open _C:\\Users\\some_user_\\config_ now.", "Open <i0><x1/></i0> now.", "C:\\Users\\some_user_\\config"),
            ("Copy to _\\\\DC01\\share_ then.", "Copy to <i0><x1/></i0> then.", "\\\\DC01\\share"),
        )
        for source, masked, atom in cases:
            with self.subTest(source=source):
                segment = plan_page(source + "\n").segments[0]
                self.assertEqual(segment.masked, masked)
                self.assertIn(atom, segment.protected)

    def test_italic_words_after_a_path_stay_translatable(self):
        segment = plan_page("See _C:\\Windows is the folder_ here.\n").segments[0]
        self.assertEqual(segment.masked, "See <i0><x1/> is the folder</i0> here.")

    def test_korean_particle_after_the_italic_path_keeps_the_emphasis(self):
        korean = "예를 들어 경로 <i0><x1/></i0>의 경우 Windows는 다음을 실행하려고 합니다:"
        completions = FakeCompletions(lambda _ident, _text, _attempt: korean)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, _stats = translate_page(self.SOURCE, "ko", "test-model", client)
        self.assertIn("C:\\Program Files\\Some Folder\\Service.exe", output)
        self.assertEqual(markdown_problems(self.SOURCE, output), [])


class InsistedUnchangedCopyTests(unittest.TestCase):
    # Main wave 47293510046 and retry 47297400174 rejected this table cell in
    # code-review-tools.md for uk every time: the model correctly kept it.
    LANGUAGES = "| GA | C# · Go · Java · JavaScript · JSX · JSON · PHP · Python · Ruby · Scala · Terraform · TypeScript · TSX |\n"

    def translate(self, source, transform=lambda _ident, text, _attempt: text):
        completions = FakeCompletions(transform)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        return translate_page(source, "uk", "gpt-6-luna", client), completions

    def test_a_list_of_names_returned_unchanged_on_every_attempt_is_kept(self):
        source = "| Status | Languages |\n| --- | --- |\n" + self.LANGUAGES
        (output, _stats), completions = self.translate(
            source, lambda _ident, text, _attempt: text.replace("Status", "Статус").replace("Languages", "Мови"))
        self.assertIn("C# · Go · Java · JavaScript", output)
        # The retries carry the names-only rule before the copy is accepted.
        self.assertTrue(any("Return a row unchanged only when" in message["content"]
                            for request in completions.requests for message in request["messages"]))

    def test_a_translated_retry_still_wins(self):
        source = "# Hello wonderful world\n"
        (output, _stats), _ = self.translate(
            source, lambda _ident, text, attempt: text if attempt == 1 else "# Привіт, чудовий світе")
        self.assertIn("Привіт", output)

    def test_linked_tool_names_returned_unchanged_on_every_attempt_are_kept(self):
        # HackTricks main waves 49125681323 to 50624954750 rejected these leaves in every
        # language: "the", "Exchange" and "Force" made the linked names look like English prose.
        for source in ("| Tool | Use |\n| --- | --- |\n"
                       "| [John the Ripper jumbo](https://github.com/openwall/john) | Passwort |\n",
                       "## References\n\n- [9] [John the Ripper](https://github.com/openwall/john)\n",
                       "- [IBM X-Force Exchange](https://exchange.xforce.ibmcloud.com/) "
                       "<sup>[[16]](#references)</sup>\n",
                       "## References\n\n- [3] [Have I Been Pwned](https://haveibeenpwned.com/)\n",
                       "- [Hak5 WiFi Pineapple](https://docs.hak5.org/wifi-pineapple/)\n",
                       "## References\n\n- [2] [RFC 9110, section 7.6.1 — Connection]"
                       "(https://www.rfc-editor.org/rfc/rfc9110.html#section-7.6.1)\n"):
            with self.subTest(source=source):
                (output, _stats), _ = self.translate(
                    source, lambda _ident, text, _attempt: text.replace("References", "Посилання")
                    .replace("Tool", "Інструмент").replace("Use", "Використання"))
                label = re.search(r"\]? ?\[([^\]]+)\]\(http", source)[1]
                self.assertIn(f"[{label}](http", output)

    def test_reference_number_in_native_digits_is_written_back(self):
        # Hindi wave 50628835702: retries wrote "[9]" as "[९]", so the reference check
        # rejected the unchanged name on every attempt.
        source = "## References\n\n- [9] [John the Ripper](https://github.com/openwall/john)\n"
        completions = FakeCompletions(lambda _ident, text, attempt: text.replace("References", "संदर्भ")
                                      if attempt == 1 else text.replace(">9<", ">९<"))
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        output, _stats = translate_page(source, "hi", "gpt-6-luna", client)
        self.assertIn("- [9] [John the Ripper](https://github.com/openwall/john)", output)
        segment = plan_page("- [9] [John the Ripper](https://github.com/openwall/john)\n").segments[0]
        self.assertEqual(keep_reference_number(segment, "<x0/>१०<x1/> <a2>John the Ripper</a2>"),
                         "<x0/>10<x1/> <a2>John the Ripper</a2>")

    def test_linked_english_titles_are_not_kept_unchanged(self):
        for source in ("- [Managing the protected branches](https://docs.github.com/x)\n",
                       "- [Read the logs for the target account](https://example.com/)\n",
                       "- [See the docs.](https://example.com/)\n"):
            with self.subTest(source=source), self.assertRaisesRegex(RuntimeError, "failed after targeted retries"):
                self.translate(source)

    def test_common_english_words_are_never_kept_unchanged(self):
        for source in ("# Hello wonderful world\n", "## Useful Network Commands\n",
                       "Read the logs for the target account\n"):
            with self.subTest(source=source), self.assertRaisesRegex(RuntimeError, "failed after targeted retries"):
                self.translate(source)
class EditionAlphabetTests(unittest.TestCase):
    def test_a_short_russian_leaf_is_rejected_on_serbian_and_ukrainian(self):
        # 19 words, below the language identification minimum (Cloud wave 47296597168).
        segment = plan_page("For TLS passthrough the backend terminates TLS, and terminating listeners need "
                            "controller-supported route and protocol combinations.\n").segments[0]
        russian = ("При сквозной передаче TLS завершается на бэкенде, а слушателям с завершением TLS требуются "
                   "поддерживаемые контроллером сочетания маршрутов и протоколов.")
        for language in ("sr", "uk"):
            with self.subTest(language=language):
                self.assertFalse(validate_segment(segment, russian, language)[0])
        serbian = ("Kod TLS passthrough-a TLS se završava na backendu, a slušaocima koji završavaju TLS potrebne su "
                   "kombinacije ruta i protokola koje kontroler podržava.")
        self.assertEqual(validate_segment(segment, serbian, "sr"), (True, ""))
