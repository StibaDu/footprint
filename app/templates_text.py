from __future__ import annotations

from typing import Any

from . import languages


def display_name(profile: dict[str, Any]) -> str:
    return (profile.get("full_name") or "").strip() or "Betroffene Person"


def all_emails(profile: dict[str, Any], fallback: str = "") -> list[str]:
    values: list[str] = []
    for email in list(profile.get("emails") or []) + ([fallback] if fallback else []):
        email = (email or "").strip()
        if email and email.lower() not in {e.lower() for e in values}:
            values.append(email)
    return values


def signature(profile: dict[str, Any]) -> str:
    return display_name(profile)


def _identity_lines(
    profile: dict[str, Any],
    *,
    include_address: bool,
    include_phone: bool,
    include_dob: bool,
    include_emails: bool,
    language: str,
    reply_email: str = "",
) -> list[str]:
    lines: list[str] = []
    if language == "ja":
        lines.append(f"- 氏名: {display_name(profile)}")
        if profile.get("aliases"):
            lines.append(f"- 旧氏名・別表記: {', '.join(profile['aliases'])}")
        if include_address:
            for address in profile.get("addresses") or []:
                lines.append(f"- 住所: {' '.join(str(address).split())}")
        if include_emails:
            emails = all_emails(profile, reply_email)
            if emails:
                lines.append(f"- メールアドレス: {', '.join(emails)}")
        if include_phone and profile.get("phones"):
            lines.append(f"- 電話番号: {', '.join(profile['phones'])}")
        if include_dob and profile.get("date_of_birth"):
            lines.append(f"- 生年月日: {profile['date_of_birth']}")
        if profile.get("city"):
            lines.append(f"- 市区町村: {profile['city']}")
    elif language == "de":
        lines.append(f"- Name: {display_name(profile)}")
        if profile.get("aliases"):
            lines.append(f"- Frühere Namen / Schreibweisen: {', '.join(profile['aliases'])}")
        if include_address:
            for address in profile.get("addresses") or []:
                lines.append(f"- Anschrift: {' '.join(str(address).split())}")
        if include_emails:
            emails = all_emails(profile, reply_email)
            if emails:
                lines.append(f"- E-Mail-Adresse(n): {', '.join(emails)}")
        if include_phone and profile.get("phones"):
            lines.append(f"- Telefonnummer(n): {', '.join(profile['phones'])}")
        if include_dob and profile.get("date_of_birth"):
            lines.append(f"- Geburtsdatum: {profile['date_of_birth']}")
        if profile.get("city"):
            lines.append(f"- Ort: {profile['city']}")
    else:
        lines.append(f"- Name: {display_name(profile)}")
        if profile.get("aliases"):
            lines.append(f"- Former names / spellings: {', '.join(profile['aliases'])}")
        if include_address:
            for address in profile.get("addresses") or []:
                lines.append(f"- Address: {' '.join(str(address).split())}")
        if include_emails:
            emails = all_emails(profile, reply_email)
            if emails:
                lines.append(f"- Email address(es): {', '.join(emails)}")
        if include_phone and profile.get("phones"):
            lines.append(f"- Phone number(s): {', '.join(profile['phones'])}")
        if include_dob and profile.get("date_of_birth"):
            lines.append(f"- Date of birth: {profile['date_of_birth']}")
        if profile.get("city"):
            lines.append(f"- City: {profile['city']}")
    return lines


def broker_request(
    profile: dict[str, Any],
    broker: dict[str, Any],
    *,
    reply_email: str = "",
    language: str | None = None,
) -> dict[str, str]:
    language = languages.normalize_language(language, "") or languages.language_for_broker(broker)
    identifiers = set(broker.get("identifiers") or []) | set(broker.get("optional_identifiers") or [])
    categories = set(broker.get("categories") or [])
    include_address = bool(profile.get("addresses")) and (
        "address" in identifiers or not identifiers or bool(categories & {"address-trading", "people-search", "phone-directory", "company-directory"})
    )
    include_phone = bool(profile.get("phones")) and ("phone" in identifiers or "phone-directory" in categories)
    include_dob = bool(profile.get("date_of_birth")) and profile.get("disclose_dob", False) and "birthDate" in identifiers
    include_emails = True

    name = display_name(profile)
    identity = _identity_lines(
        profile,
        include_address=include_address,
        include_phone=include_phone,
        include_dob=include_dob,
        include_emails=include_emails,
        language=language,
        reply_email=reply_email,
    )
    sign = signature(profile)
    broker_name = broker.get("name") or broker.get("id") or "datenschutz"

    if language == "ja":
        subject = f"個人データの消去請求（GDPR第17条）– {name}"
        body = "\n".join(
            [
                "ご担当者様",
                "",
                f"私は、貴社が保有する私の個人データのすべてを消去し、{broker_name} に掲載されている私の情報を削除することを、"
                "EU一般データ保護規則（GDPR）第17条に基づき請求いたします。",
                "",
                "あわせて、直接マーケティングを目的とした私の個人データの処理および第三者への提供について、"
                "GDPR第21条2項に基づき異議を申し立てます。",
                "",
                "以下の情報は私のみに該当します。同姓同名の他の方と混同されないようお願いいたします。",
                *identity,
                "",
                "消去が完了しましたら、書面にてご連絡ください。私に関する個人データを保有していない場合は、その旨もご連絡ください。"
                "第三者に個人データを提供された場合は、GDPR第19条に基づき当該第三者へ通知してください。法令上の保存義務により"
                "一部のデータを保存する必要がある場合は、保存するデータとその理由を具体的にご連絡いただき、処理を法令上必要な範囲に"
                "限定してください。",
                "",
                "何卒よろしくお願い申し上げます。",
                sign,
            ]
        )
        legal = "GDPR第17条（消去）、第21条2項（直接マーケティングへの異議）、第19条（受領者への通知）"
    elif language == "de":
        subject = f"Antrag auf Löschung personenbezogener Daten gemäß Art. 17 DSGVO – {name}"
        body = "\n".join(
            [
                "Sehr geehrte Damen und Herren,",
                "",
                f"hiermit beantrage ich die Löschung aller personenbezogenen Daten, die Sie über mich speichern, "
                f"und die Löschung meiner Einträge aus {broker_name}.",
                "",
                "Ich stütze mich auf Art. 17 DSGVO (Recht auf Löschung) und widerspreche zugleich der Verarbeitung "
                "meiner Daten für Zwecke der Direktwerbung sowie der Weitergabe an Dritte gemäß Art. 21 Abs. 2 DSGVO.",
                "",
                "Bitte ordnen Sie die folgenden Angaben ausschließlich mir zu und keine anderen Personen mit "
                "ähnlichem Namen zuzuordnen:",
                *identity,
                "",
                "Bitte bestätigen Sie mir die Löschung schriftlich. Sofern Sie keine Daten über mich gespeichert haben, "
                "teilen Sie mir dies bitte ebenfalls mit. Wenn Sie Daten an Dritte weitergegeben haben, unterrichten "
                "Sie diese bitte gemäß Art. 19 DSGVO. Sollten Sie einzelne Daten aufgrund gesetzlicher "
                "Aufbewahrungspflichten weiter speichern müssen, teilen Sie mir dies bitte konkret mit und "
                "beschränken Sie die Verarbeitung auf das gesetzlich Erforderliche.",
                "",
                "Mit freundlichen Grüßen",
                sign,
            ]
        )
        legal = "Art. 17 DSGVO (Löschung), Art. 21 Abs. 2 DSGVO (Widerspruch gegen Direktwerbung), Art. 19 DSGVO (Mitteilung an Empfänger)"
    else:
        subject = f"Request for erasure of personal data under Article 17 GDPR – {name}"
        body = "\n".join(
            [
                "Dear Sir or Madam,",
                "",
                f"I hereby request the erasure of all personal data you hold about me and the removal of my records from {broker_name}.",
                "",
                "I rely on Article 17 GDPR (right to erasure) and object to the processing of my data for direct marketing "
                "and to its disclosure to third parties under Article 21(2) GDPR.",
                "",
                "Please match the details below only to me and not to other people with a similar name:",
                *identity,
                "",
                "Please confirm the erasure in writing. If you hold no data about me, please confirm this as well. If you "
                "have disclosed my data to third parties, please notify them under Article 19 GDPR. If you must retain "
                "specific data due to statutory retention obligations, please tell me exactly what you retain and why, "
                "and restrict processing to what is legally required.",
                "",
                "Kind regards",
                sign,
            ]
        )
        legal = "Article 17 GDPR (erasure), Article 21(2) GDPR (objection to direct marketing), Article 19 GDPR (notification to recipients)"
    return {"subject": subject, "body": body, "language": language, "legal_basis": legal}


def custom_request(
    profile: dict[str, Any],
    *,
    site_name: str,
    url: str,
    language: str = "de",
    reply_email: str = "",
    include_address: bool = False,
) -> dict[str, str]:
    language = languages.normalize_language(language, "de")
    name = display_name(profile)
    identity = _identity_lines(
        profile,
        include_address=include_address and bool(profile.get("addresses")),
        include_phone=False,
        include_dob=False,
        include_emails=True,
        language=language,
        reply_email=reply_email,
    )
    sign = signature(profile)
    site = site_name or url
    if language == "ja":
        subject = f"個人データの消去請求（GDPR第17条）– {name}"
        body = "\n".join(
            [
                "ご担当者様",
                "",
                f"{url} において、私に関する個人データが公開または保存されています。これらのデータを遅滞なく消去し、"
                "公開を停止するよう請求いたします。",
                "",
                "私はGDPR第17条（消去権）に基づき請求いたします。また、直接マーケティングを目的として私のデータが処理され、"
                "または公開されている範囲について、GDPR第21条2項に基づき異議を申し立てます。",
                "",
                "以下の情報に該当するすべての記録をご確認ください。",
                *identity,
                f"- 対象URL: {url}",
                "",
                "消去が完了しましたら書面にてご連絡ください。法令上の例外に該当するとお考えの場合は、その理由をご説明ください。"
                "貴社がデータ管理者ではない場合は、本メッセージを管理者へ転送し、その旨を私にご連絡ください。",
                "",
                "何卒よろしくお願い申し上げます。",
                sign,
            ]
        )
        legal = "GDPR第17条（消去）、第21条2項（直接マーケティングへの異議）"
    elif language == "de":
        subject = f"Aufforderung zur Löschung personenbezogener Daten gemäß Art. 17 DSGVO – {name}"
        body = "\n".join(
            [
                "Sehr geehrte Damen und Herren,",
                "",
                f"auf {url} sind personenbezogene Daten über mich veröffentlicht bzw. gespeichert. Ich fordere Sie auf, "
                "diese Daten unverzüglich zu löschen und die Veröffentlichung zu unterlassen.",
                "",
                "Ich stütze mich auf Art. 17 DSGVO (Recht auf Löschung). Soweit Sie meine Daten für Zwecke der "
                "Direktwerbung verarbeiten oder öffentlich zugänglich machen, widerspreche ich dem gemäß Art. 21 Abs. 2 DSGVO.",
                "",
                "Bitte prüfen Sie alle Datensätze, die sich auf die folgenden Angaben beziehen:",
                *identity,
                f"- Betroffene URL: {url}",
                "",
                "Bitte bestätigen Sie mir die Löschung schriftlich und teilen Sie mir mit, falls Sie der Auffassung sind, "
                "dass eine gesetzliche Ausnahme greift. Falls Sie nicht der Verantwortliche sind, leiten Sie diese "
                "Nachricht bitte an den Verantwortlichen weiter und informieren Sie mich darüber.",
                "",
                "Mit freundlichen Grüßen",
                sign,
            ]
        )
        legal = "Art. 17 DSGVO (Löschung), Art. 21 Abs. 2 DSGVO (Widerspruch gegen Direktwerbung)"
    else:
        subject = f"Request for erasure of personal data under Article 17 GDPR – {name}"
        body = "\n".join(
            [
                "Dear Sir or Madam,",
                "",
                f"Personal data about me is published or stored at {url}. I request that you erase this data without undue delay "
                "and stop publishing it.",
                "",
                "I rely on Article 17 GDPR (right to erasure). To the extent you process my data for direct marketing or make it "
                "publicly available, I object under Article 21(2) GDPR.",
                "",
                "Please check all records matching the details below:",
                *identity,
                f"- URL concerned: {url}",
                "",
                "Please confirm the erasure in writing and tell me if you believe a legal exception applies. If you are not the "
                "controller, please forward this message to the controller and let me know.",
                "",
                "Kind regards",
                sign,
            ]
        )
        legal = "Article 17 GDPR (erasure), Article 21(2) GDPR (objection to direct marketing)"
    return {"subject": subject, "body": body, "language": language, "legal_basis": legal}


def account_deletion_request(
    profile: dict[str, Any],
    *,
    service_name: str,
    domain: str,
    language: str = "de",
    reply_email: str = "",
    account_emails: list[str] | None = None,
) -> dict[str, str]:
    language = languages.normalize_language(language, "de")
    name = display_name(profile)
    emails = all_emails(profile, reply_email)
    if account_emails:
        for email in account_emails:
            if email and email.lower() not in {e.lower() for e in emails}:
                emails.append(email)
    sign = signature(profile)
    if language == "ja":
        subject = f"アカウント削除および個人データの消去請求（GDPR第17条）– {service_name}"
        body = "\n".join(
            [
                "ご担当者様",
                "",
                f"私は、{service_name}（{domain}）のユーザーアカウントを完全に削除し、GDPR第17条に基づき、"
                "私のアカウントまたはサービス利用に関連するすべての個人データの消去を請求いたします。",
                "",
                "アカウントおよび関連するすべてのデータ（プロフィール情報、利用履歴、通信履歴を含む）を削除してください。"
                "貴社側で削除できない場合は、直接削除できるリンクまたは具体的な削除手順をお送りください。",
                "",
                "本人確認のための情報:",
                f"- 氏名: {name}",
            ]
            + ([f"- アカウントのメールアドレス: {', '.join(emails)}"] if emails else [])
            + [
                "",
                "完全に削除されたことを書面にてご連絡ください。法令上の保存義務により一部のデータを保存する必要がある場合は、"
                "保存するデータとその理由を具体的にご連絡いただき、処理を法令上必要な範囲に限定してください。",
                "",
                "何卒よろしくお願い申し上げます。",
                sign,
            ]
        )
        legal = "GDPR第17条（消去）、契約解除・アカウント削除"
    elif language == "de":
        subject = f"Kontolöschung und Löschung personenbezogener Daten gemäß Art. 17 DSGVO – {service_name}"
        body = "\n".join(
            [
                "Sehr geehrte Damen und Herren,",
                "",
                f"ich möchte mein Benutzerkonto bei {service_name} ({domain}) vollständig löschen lassen und beantrage "
                "gemäß Art. 17 DSGVO die Löschung aller personenbezogenen Daten, die mit meinem Konto oder meiner "
                "Nutzung verbunden sind.",
                "",
                "Bitte löschen Sie mein Konto und alle zugehörigen Daten, einschließlich Profil-, Nutzungs- und "
                "Kommunikationsdaten. Sollten Sie die Löschung nicht selbst durchführen können, senden Sie mir bitte "
                "einen direkten Löschlink oder eine konkrete Anleitung zur Kontolöschung.",
                "",
                "Zu meiner Identifizierung:",
                f"- Name: {name}",
            ]
            + ([f"- E-Mail-Adresse(n) des Kontos: {', '.join(emails)}"] if emails else [])
            + [
                "",
                "Bitte bestätigen Sie mir die vollständige Löschung schriftlich. Sofern einzelne Daten aufgrund "
                "gesetzlicher Aufbewahrungspflichten weiter gespeichert werden müssen, teilen Sie mir dies bitte "
                "konkret mit und beschränken Sie die Verarbeitung auf das gesetzlich Erforderliche.",
                "",
                "Mit freundlichen Grüßen",
                sign,
            ]
        )
        legal = "Art. 17 DSGVO (Löschung); Vertragskündigung / Kontolöschung"
    else:
        subject = f"Account deletion and erasure of personal data under Article 17 GDPR – {service_name}"
        body = "\n".join(
            [
                "Dear Sir or Madam,",
                "",
                f"I want to delete my user account at {service_name} ({domain}) and request the erasure of all personal data "
                "connected to my account or my use of the service under Article 17 GDPR.",
                "",
                "Please delete my account and all associated data, including profile, usage and communication data. If you "
                "cannot perform the deletion yourself, please send me a direct deletion link or specific instructions.",
                "",
                "To identify me:",
                f"- Name: {name}",
            ]
            + ([f"- Account email address(es): {', '.join(emails)}"] if emails else [])
            + [
                "",
                "Please confirm the complete deletion in writing. If you must retain specific data due to statutory retention "
                "obligations, please tell me exactly what you retain and why, and restrict processing to what is legally required.",
                "",
                "Kind regards",
                sign,
            ]
        )
        legal = "Article 17 GDPR (erasure); account cancellation"
    return {"subject": subject, "body": body, "language": language, "legal_basis": legal}


def followup_body(profile: dict[str, Any], target_name: str, original_sent_at: str, language: str = "de") -> str:
    language = languages.normalize_language(language, "de")
    name = display_name(profile)
    sign = signature(profile)
    date_text = (original_sent_at or "")[:10]
    if language == "ja":
        return "\n".join(
            [
                "ご担当者様",
                "",
                f"{date_text} に、{target_name} に関する私の個人データの消去をGDPR第17条に基づき請求するメールをお送りしましたが、"
                "未だ最終的な回答をいただいておりません。",
                "",
                "GDPR第12条3項に定められた1か月の回答期限について改めてご案内いたします。消去を完了した旨をご連絡いただくか、"
                "消去をお断りになる場合はその具体的な理由をご説明ください。",
                "",
                "何卒よろしくお願い申し上げます。",
                sign,
            ]
        )
    if language == "de":
        return "\n".join(
            [
                "Sehr geehrte Damen und Herren,",
                "",
                f"am {date_text} habe ich Ihnen einen Antrag auf Löschung meiner personenbezogenen Daten nach Art. 17 DSGVO "
                f"bezüglich {target_name} gesendet. Bislang habe ich keine abschließende Bestätigung erhalten.",
                "",
                "Ich erinnere an die gesetzliche Antwortfrist von einem Monat nach Art. 12 Abs. 3 DSGVO und bitte um "
                "Bestätigung der Löschung oder um eine konkrete Begründung, falls Sie die Löschung verweigern.",
                "",
                "Mit freundlichen Grüßen",
                sign,
            ]
        )
    return "\n".join(
        [
            "Dear Sir or Madam,",
            "",
            f"On {date_text} I sent you a request under Article 17 GDPR to erase my personal data concerning {target_name}. "
            "I have not yet received a final confirmation.",
            "",
            "I would like to remind you of the one-month response period under Article 12(3) GDPR and ask you to confirm the "
            "erasure or explain in concrete terms why you refuse it.",
            "",
            "Kind regards",
            sign,
        ]
    )


def followup_subject(language: str, original_subject: str) -> str:
    language = languages.normalize_language(language, "de")
    prefix = {"de": "Erinnerung: ", "ja": "督促：", "en": "Reminder: "}.get(language, "Reminder: ")
    return prefix + (original_subject or "")
