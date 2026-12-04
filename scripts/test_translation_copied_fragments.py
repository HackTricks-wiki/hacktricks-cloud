"""Copied English fragments inside otherwise translated reader prose."""

import unittest

import translation_backlog as backlog
from segment_translator import plan_page, validate_segment
from translation_quality import (
    copied_english_fragment_locations, copied_english_fragments, copied_english_prose_locations, copied_prose,
    copied_sentence, english_callout_locations, mixed_english_prose, mixed_english_prose_locations,
)

UNTRANSLATED = "untranslated or wrong-language reader text"

# Shortened from published Main pages that every older check accepted.
IPC_SOURCE = (
    "# IPC\n\n"
    "5. Task **B** interacts with the **bootstrap server** to execute a bootstrap **lookup for the service** "
    "name (`bootstrap_lookup`). If the lookup is successful, the **server duplicates the SEND right**.\n"
)
IPC_JAPANESE = (
    "# IPC\n\n"
    "5. タスク **B** は **bootstrap server** とやり取りし、サービス名に対する bootstrap **lookup for the service** "
    "を実行します（`bootstrap_lookup`)。lookup が成功すると、**server は SEND 権を複製**します。\n"
)
WPS_SOURCE = (
    "# WPS\n\n"
    "The Airgeddon equivalents are the interactive **(bully) Pixie Dust attack** and **(reaver) Pixie Dust attack** "
    "entries in its WPS menu; no supported CLI parameter selects either entry.\n"
)
WPS_CHINESE = (
    "# WPS\n\n"
    "The Airgeddon equivalents are the interactive **(bully) Pixie Dust attack** and **(reaver) Pixie Dust attack** "
    "entries in its WPS 菜单；没有受支持的 CLI 参数可以选择其中任一项。\n"
)
TCC_SOURCE = (
    "# TCC\n\n"
    "> [!CAUTION]\n"
    "> Compromising an iCloud-entitled binary extends the attack from a **single device to the entire Apple "
    "ecosystem**: other Macs, iPhones, iPads, Apple Watch. iCloud Keychain sync means passwords from all devices "
    "are accessible.\n"
)
# An older English wording that the current source no longer contains.
TCC_CHINESE = (
    "# TCC\n\n"
    "> [!CAUTION]\n"
    "> Compromising an iCloud-entitled binary can extend the attack from a **single device to the entire Apple "
    "ecosystem**: other Macs, iPhones, iPads, and Apple Watch. iCloud Keychain sync means passwords from all devices "
    "are accessible.\n"
)


class ProductionCases(unittest.TestCase):
    CASES = (
        ("ja", IPC_SOURCE, IPC_JAPANESE, [{"line": 3, "end_line": 3}]),
        ("zh", WPS_SOURCE, WPS_CHINESE, [{"line": 3, "end_line": 3}]),
        ("zh", TCC_SOURCE, TCC_CHINESE, [{"line": 3, "end_line": 4}]),
    )

    def test_older_checks_miss_the_copied_fragments(self):
        for language, source, localized, _ in self.CASES:
            with self.subTest(language=language, source=source[:12]):
                self.assertFalse(copied_prose(source, localized))
                self.assertFalse(copied_sentence(source, localized))
                self.assertEqual(copied_english_prose_locations(source, localized), [])

    def test_fragments_are_found_and_located(self):
        for language, source, localized, locations in self.CASES:
            with self.subTest(language=language, source=source[:12]):
                self.assertTrue(copied_english_fragments(source, localized, language))
                self.assertEqual(copied_english_fragment_locations(source, localized, language), locations)

    def test_reported_fragments(self):
        self.assertEqual(copied_english_fragments(IPC_SOURCE, IPC_JAPANESE, "ja"),
                         ["bootstrap lookup for the service"])
        self.assertEqual(copied_english_fragments(TCC_SOURCE, TCC_CHINESE, "zh"), [
            "the attack from a single device to the entire Apple ecosystem",
            "iCloud Keychain sync means passwords from all devices are accessible",
        ])

    def test_final_page_validation_rejects_the_pages(self):
        for language, source, localized, _ in self.CASES:
            with self.subTest(language=language, source=source[:12]):
                self.assertIn(UNTRANSLATED, backlog.chapter_validation_problems(source, localized, language))

    def test_translated_pages_pass(self):
        japanese = (
            "# IPC\n\n"
            "5. タスク **B** は **bootstrap server** とやり取りし、サービス名の bootstrap **ルックアップ** "
            "を実行します（`bootstrap_lookup`)。ルックアップが成功すると、**server は SEND 権を複製**します。\n"
        )
        chinese = (
            "# WPS\n\n"
            "Airgeddon 中对应的是其 WPS 菜单里的交互式 **(bully) Pixie Dust attack** 和 "
            "**(reaver) Pixie Dust attack** 条目；没有受支持的 CLI 参数可以选择其中任一项。\n"
        )
        for language, source, localized in (("ja", IPC_SOURCE, japanese), ("zh", WPS_SOURCE, chinese)):
            with self.subTest(language=language):
                self.assertEqual(copied_english_fragments(source, localized, language), [])
                self.assertNotIn(UNTRANSLATED, backlog.chapter_validation_problems(source, localized, language))


class TechnicalTextControls(unittest.TestCase):
    def assertKept(self, source, localized, language="ja"):
        self.assertEqual(copied_english_fragments(source, localized, language), [])

    def test_title_case_product_and_technique_names(self):
        source = ("Enable Microsoft Defender for Cloud and Bring Your Own Key, then review the "
                  "Center for Internet Security benchmark for the account.\n")
        self.assertKept(source, "Microsoft Defender for Cloud と Bring Your Own Key を有効にし、"
                                "Center for Internet Security のベンチマークを確認します。\n")

    def test_identifiers_and_short_names(self):
        source = "Use the iCloud Keychain and the WPS PIN with bootstrap_lookup on the target.\n"
        self.assertKept(source, "ターゲット上で iCloud Keychain と WPS PIN を bootstrap_lookup とともに使います。\n")

    def test_code_links_and_quotations_are_not_prose(self):
        command = "use the token for the service account"
        source = (f"Run `{command}` and read [how to use the token for the service]"
                  f"(https://example.test/how-to-use-the-token-for-the-service).\n\n"
                  f"> The attacker can use the token for the service account.\n\n"
                  f"The error reads \"you are not allowed to use the token for this service\" here.\n\n"
                  f"```text\nthe attacker can use the token for the service account\n```\n")
        localized = (f"`{command}` を実行します。\n\n"
                     f"> The attacker can use the token for the service account.\n\n"
                     f"エラーは \"you are not allowed to use the token for this service\" です。\n\n"
                     f"```text\nthe attacker can use the token for the service account\n```\n")
        self.assertKept(source, localized)

    def test_code_ends_a_run(self):
        source = "The value of `X` is the name of the service.\n"
        self.assertKept(source, "`X` の値はサービス名です。The value of\n")

    def test_english_kept_only_where_the_source_has_none(self):
        source = "サービス名は lookup for the service と呼ばれます。\n"
        self.assertKept("Read the page.\n", source)

    def test_latin_languages_need_a_longer_copied_clause(self):
        source = "The attacker can read the secret from the instance metadata service.\n"
        # Four words with two function words are allowed in a Latin script.
        self.assertEqual(copied_english_fragments(
            source, "L'attaquant lit the secret from the instance de métadonnées.\n", "fr"), [])
        self.assertEqual(copied_english_fragments(
            source, "Entonces the attacker can read the secret from the instance metadata service.\n", "es",
        ), ["the attacker can read the secret from the instance metadata service"])

    def test_cited_titles_in_link_text(self):
        # Reference lists keep the original article title as link text.
        source = "- [1] [How MCP servers can attack you before you ever use them](https://example.test/a)\n"
        self.assertKept(source, source)
        self.assertKept(source, source, "es")

    def test_ui_labels_written_completely_in_emphasis(self):
        source = ("Keep **Stop sharing after files have been sent** enabled.\n\n"
                  "The *The Worm Is in the Root* study showed the attack.\n")
        self.assertKept(source, "**Stop sharing after files have been sent** を有効のままにします。\n\n"
                                "*The Worm Is in the Root* の研究は攻撃を示しました。\n")

    def test_emphasized_names_next_to_one_english_word(self):
        # Main hi/el/ja: the label or title is kept and one plain word follows it.
        source = ("3. Keep **Stop sharing after files have been sent** enabled for one recipient.\n\n"
                  "The original *(Windows) Hello from the other side* slides describe two techniques.\n")
        self.assertKept(source, "3. one recipient के लिए **Stop sharing after files have been sent** enabled रखें।\n\n"
                                "Original *(Windows) Hello from the other side* slides में दो techniques हैं।\n", "hi")

    def test_label_before_a_colon(self):
        source = "- Restrict users from recovering BitLocker keys for their owned devices: set in Device settings.\n"
        self.assertKept(source, "- Restrict users from recovering BitLocker keys for their owned devices: "
                                "konfigureerbaar in Device settings.\n", "af")

    def test_menu_entries_in_corner_brackets_and_guillemets(self):
        source = "Select Find out what writes to this address in the menu.\n"
        self.assertKept(source, "メニューで「**Find out what writes to this address**」を選択します。\n")
        self.assertKept(source, "Wählen Sie „Find out what writes to this address“ im Menü.\n", "de")
        self.assertKept(source, "Choisissez «Find out what writes to this address» dans le menu.\n", "fr")

    def test_untranslated_sentence_and_heading_are_still_found(self):
        source = "## Why the primitive is dangerous\n\nThis is useful when you need to:\n"
        self.assertEqual(copied_english_fragments(source, "## Why the primitive is dangerous\n\n说明：\n", "zh"),
                         ["Why the primitive is dangerous"])
        self.assertEqual(copied_english_fragments(source, "## 原因\n\nThis is useful when you need to:\n", "zh"),
                         ["This is useful when you need to"])

    def test_short_untranslated_table_header_in_a_latin_edition(self):
        # Main tr wifi-fundamentals: one header cell stayed in English.
        source = ("| Family | How the link is established | Data protection |\n|---|---|---|\n"
                  "| WEP | Shared key | RC4 |\n")
        turkish = ("| Aile | How the link is established | Veri koruması |\n|---|---|---|\n"
                   "| WEP | Paylaşılan anahtar | RC4 |\n")
        self.assertEqual(copied_english_fragments(source, turkish, "tr"), ["How the link is established"])
        self.assertEqual(copied_english_fragment_locations(source, turkish, "tr"), [{"line": 1, "end_line": 1}])
        # A Title Case technique name in a heading is still a name.
        self.assertKept("## Pass the Hash with Mimikatz\n", "## Pass the Hash with Mimikatz\n", "tr")

    def test_sentence_starting_with_a_capitalized_verb(self):
        # Main el wifi-direct: every other word is a Title Case option name.
        source = ("Repeat with Contacts Only and Everyone-for-10-Minutes. Compare who can discover the device.\n")
        greek = ("Repeat with Contacts Only and Everyone-for-10-Minutes. Compare ποιοι μπορούν να εντοπίσουν "
                 "τη συσκευή.\n")
        self.assertEqual(copied_english_fragments(source, greek, "el"),
                         ["Repeat with Contacts Only and Everyone-for-10-Minutes"])
        # A product name at the start of a block is not a sentence verb.
        self.assertKept("Microsoft Defender for Cloud and Bring Your Own Key are enabled.\n",
                        "Microsoft Defender for Cloud and Bring Your Own Key を有効にします。\n")

    def test_untranslated_parenthetical_note_is_reported(self):
        # Main it dcsync keeps this note, which the es, fr, de, pt, pl and tr
        # editions translate. It is an instruction, not an event name.
        source = ("- Security Event ID 4662 (Audit Policy for object must be enabled) – An operation was "
                  "performed on an object\n")
        italian = ("- Security Event ID 4662 (Audit Policy for object must be enabled) – È stata eseguita "
                   "un'operazione su un oggetto\n")
        self.assertEqual(copied_english_fragments(source, italian, "it"), ["Audit Policy for object must be enabled"])

    def test_copied_clause_written_completely_in_emphasis(self):
        # Corpus cases that were hidden while any fully emphasized run counted as a label.
        cases = (
            ("ja", "If you can enumerate **pods and/or services** in other namespaces, look for \"tiller\".\n",
             "異なる namespace の **pods and/or services を列挙**できる場合は、それらを探します。\n",
             ["pods and or services"]),
            ("el", "The **attributes that each user can have and modify** (like email or first name) can be "
                   "configured in Okta.\n",
             "Τα **attributes that each user can have and modify** (όπως email ή first name) μπορούν να "
             "ρυθμιστούν στην Okta.\n",
             ["attributes that each user can have and modify"]),
            ("hi", "- Invite guests (_can be turned off_).\n",
             "- Guests को invite करना (_can be turned off_)।\n", ["can be turned off"]),
            ("sw", "| Event | Source |\n|---|---|\n| *(none for the capture itself)* | — |\n",
             "| Tukio | Chanzo |\n|---|---|\n| *(none for the capture itself)* | — |\n",
             ["none for the capture itself"]),
        )
        for language, source, localized, fragments in cases:
            with self.subTest(language=language):
                self.assertEqual(copied_english_fragments(source, localized, language), fragments)
        # A UI label that starts with a capital letter is still a name.
        self.assertKept("Enable the **Pointer must end with specific offsets** filter.\n",
                        "**Pointer must end with specific offsets** フィルターを有効にします。\n")

    def test_bold_titles_and_settings_versus_bold_copied_sentences(self):
        # Capitalized bold or italic text is a name, setting or title unless it reads as a clause.
        kept = (
            ("Keep **Stop sharing after files have been sent** enabled for one recipient.\n",
             "一人の受信者には **Stop sharing after files have been sent** を有効にしたままにします。\n"),
            ("The 2026 *The Worm Is in the Root* study showed a concatenated attack.\n",
             "2026年の *The Worm Is in the Root* の研究では、連鎖攻撃が示されました。\n"),
            ("- **Guest user access is restricted to properties and memberships of their own directory objects** "
             "is the most restrictive option.\n",
             "- **Guest user access is restricted to properties and memberships of their own directory objects** "
             "は最も制限の厳しい設定です。\n"),
            ("Open **Mail delegation** and enable **Let users delegate access to their mailbox to other users in "
             "the domain**.\n",
             "**Mail delegation** を開き、**Let users delegate access to their mailbox to other users in the "
             "domain** を有効にします。\n"),
            # A setting on its own in a list item.
            ("- **Block merge if pull request is outdated**\n", "- **Block merge if pull request is outdated**\n"),
        )
        for source, localized in kept:
            with self.subTest(source=source):
                self.assertKept(source, localized)
        copied = (
            ("zh", "- **Without this permission, IAM policies that allow access to the key are ineffective**, but "
                   "IAM policies that deny access still work.\n",
             "- **Without this permission, IAM policies that allow access to the key are ineffective**，但拒绝访问"
             "该 key 的 IAM policies 仍然有效。\n",
             ["Without this permission IAM policies that allow access to the key are ineffective"]),
            ("hi", "| Detection | **High if data events are not enabled.** S3 Tables data events are opt-in. |\n"
                   "|---|---|\n| a | b |\n",
             "| Detection | **High if data events are not enabled.** S3 Tables data events opt-in हैं। |\n"
             "|---|---|\n| a | b |\n",
             ["High if data events are not enabled"]),
            ("ja", "**The original post is** [**https://example.com/post**](https://example.com/post)\n",
             "**The original post is** [**https://example.com/post**](https://example.com/post)\n",
             ["The original post is"]),
            # A bold line on its own is a heading, not a name.
            ("uk", "**Run an inline query or saved Look through API 4.0**\n\nThe API returns rows.\n",
             "**Run an inline query or saved Look through API 4.0**\n\nAPI повертає рядки.\n",
             ["Run an inline query or saved Look through API"]),
        )
        for language, source, localized, fragments in copied:
            with self.subTest(language=language):
                self.assertEqual(copied_english_fragments(source, localized, language), fragments)

    def test_lower_case_ui_labels_marked_by_the_source(self):
        # Main ja/uk cheat-engine keep the filter name; the source puts "filter" after it.
        source = ("The **pointer must end with specific offsets** filter and its deviation option can keep "
                  "useful paths when a nearby field moves between builds.\n")
        self.assertKept(source, "**pointer must end with specific offsets** フィルターとその偏差オプションを使うと、"
                                "有用な経路を残せます。\n")
        self.assertKept(source, "Фільтр **pointer must end with specific offsets** і його параметр допустимого "
                                "відхилення дають змогу зберегти корисні шляхи.\n", "uk")
        self.assertKept("Press the **show the token for the selected account** button to copy it.\n",
                        "**show the token for the selected account** ボタンを押してコピーします。\n")
        # A label kept in a table cell.
        self.assertKept("| Step | Setting |\n|---|---|\n| 1 | Use the **pointer must end with specific offsets** "
                        "filter |\n",
                        "| 手順 | 設定 |\n|---|---|\n| 1 | **pointer must end with specific offsets** フィルターを使う |\n")
        # The same words without a UI word in the source are prose.
        self.assertEqual(copied_english_fragments(
            "The **pointer must end with specific offsets** when the chain is stable.\n",
            "**pointer must end with specific offsets** チェーンが安定している場合。\n", "ja"),
            ["pointer must end with specific offsets"])

    def test_verb_before_emphasis_does_not_make_a_label(self):
        source = "Then click **the link that was sent from the attacker** in the mail client.\n"
        self.assertEqual(copied_english_fragments(
            source, "次に **the link that was sent from the attacker** をクリックします。\n", "ja"),
            ["the link that was sent from the attacker"])

    def test_label_exemption_covers_only_the_label_occurrence(self):
        # The phrase is a filter name once and a sentence once on the same page.
        # The kept label must pass and the copied sentence must be reported.
        source = ("Enable the **pointer must end with specific offsets** filter.\n\n"
                  "In this build the pointer must end with specific offsets to be useful.\n")
        label_kept = "**pointer must end with specific offsets** フィルターを有効にします。\n\n"
        sentence_translated = "このビルドでは、ポインターが特定のオフセットで終わる必要があります。\n"
        sentence_copied = "このビルドでは the pointer must end with specific offsets と役に立ちます。\n"
        self.assertKept(source, label_kept + sentence_translated)
        self.assertEqual(copied_english_fragments(source, label_kept + sentence_copied, "ja"),
                         ["the pointer must end with specific offsets"])
        self.assertEqual(copied_english_fragment_locations(source, label_kept + sentence_copied, "ja"),
                         [{"line": 3, "end_line": 3}])
        # Bold copied prose is not a label just because its words match one.
        self.assertEqual(copied_english_fragments(
            source, label_kept + "このビルドでは **the pointer must end with specific offsets** と役に立ちます。\n",
            "ja"), ["the pointer must end with specific offsets"])

    def test_unknown_language_is_not_checked(self):
        self.assertEqual(copied_english_fragments(IPC_SOURCE, IPC_SOURCE, "en"), [])


class EnglishCallouts(unittest.TestCase):
    # The ZH page keeps this block from an older English wording. Compare it
    # with a source that has no matching text, as after a larger rewrite.
    REWRITTEN_SOURCE = (
        "# TCC\n\n"
        "> [!CAUTION]\n"
        "> A binary with iCloud entitlements reaches every device on the same Apple Account.\n"
    )

    def test_stale_english_callout_is_found_without_a_source_match(self):
        self.assertEqual(copied_english_fragments(self.REWRITTEN_SOURCE, TCC_CHINESE, "zh"), [])
        self.assertEqual(english_callout_locations(TCC_CHINESE, "zh"), [{"line": 4, "end_line": 4}])
        self.assertTrue(mixed_english_prose(self.REWRITTEN_SOURCE, TCC_CHINESE, "zh"))
        self.assertEqual(mixed_english_prose_locations(TCC_SOURCE, TCC_CHINESE, "zh"), [{"line": 3, "end_line": 4}])
        self.assertIn(UNTRANSLATED, backlog.chapter_validation_problems(self.REWRITTEN_SOURCE, TCC_CHINESE, "zh"))

    def test_translated_callout_and_english_labels_pass(self):
        translated = (
            "# TCC\n\n"
            "> [!CAUTION]\n"
            "> 攻陷具有 iCloud 权限的二进制文件，可以把攻击从**单个设备扩展到整个 Apple 生态系统**："
            "其他 Mac、iPhone、iPad 和 Apple Watch。iCloud Keychain 同步意味着所有设备上的密码都可访问。\n\n"
            "> [!TIP]\n"
            "> Microsoft Defender for Cloud and Bring Your Own Key\n\n"
            "> [!NOTE]\n"
            "> 错误信息为 \"The operation couldn't be completed because the item is not available for this user\"。\n"
        )
        self.assertEqual(english_callout_locations(translated, "zh"), [])
        self.assertFalse(mixed_english_prose(TCC_SOURCE, translated, "zh"))

    def test_quoted_citations_are_not_callouts(self):
        quotation = ("> Compromising an iCloud-entitled binary can extend the attack from a single device to the "
                     "entire Apple ecosystem, and the passwords from all devices are accessible.\n")
        self.assertEqual(english_callout_locations("# TCC\n\n" + quotation, "zh"), [])
        self.assertEqual(english_callout_locations("# TCC\n\n> [!CAUTION]\n" + quotation, "en"), [])

    def test_english_callout_in_a_latin_script_edition(self):
        page = "# TCC\n\n" + TCC_CHINESE.split("\n", 2)[2]
        self.assertEqual(english_callout_locations(page, "fr"), [{"line": 4, "end_line": 4}])


class SegmentValidation(unittest.TestCase):
    def test_segment_with_copied_clause_across_emphasis_is_retried(self):
        # Each plain run between the bold markers is too short for copied_plain_english_run().
        source = "The attacker **can read the secret** from the **instance metadata** service.\n"
        segment = plan_page(source).segments[0]
        copied = "Entonces the attacker <b0>can read the secret</b0> from the <b2>instance metadata</b2> service."
        translated = ("Entonces el atacante <b0>puede leer el secreto</b0> del servicio de "
                      "<b2>metadatos de la instancia</b2>.")
        self.assertEqual(validate_segment(segment, copied, "es"), (False, "English phrase copied"))
        self.assertEqual(validate_segment(segment, translated, "es"), (True, ""))


if __name__ == "__main__":
    unittest.main()
