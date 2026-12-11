# ERRATA — NTT DATA Audit Automator

Jeder Fehler, der eine Abgabe oder ein Review erreicht hat, wird hier mit Datum, Build-Version, Symptom, technischer Ursache, Fehlerklasse nach Knuth und dem Namen des abdeckenden Regressionstests dokumentiert.

Fehlerklassen:
- **`algorithm`** — Fachlogik oder Prompt-Regel falsch konzipiert
- **`data`** — Falsche Annahme über Struktur oder Schreibweise von Eingabedokumenten
- **`forgotten`** — Pflichtfeld, Audittyp oder Prüfregel im System nicht vorgesehen
- **`mismatch`** — Vertragsbruch zwischen Modulen oder Stufen (z. B. JSON vs. DOCX, Checkbox vs. Feststellungskategorie)
- **`surprise`** — Vorlage, Laufzeitumgebung oder Bibliothek verhält sich anders als angenommen
- **`blunder`** — Manueller Tipp-, Copy-Paste- oder Übertragungsfehler mangels technischem Gatekeeper

---

### ERR-001 — Kapitel 1.4 Verbundbeschreibung überschreitet 800 Zeichen und weicht trotz „keine Änderungen“ vom Vorbericht ab
- **Datum / Build:** 2026-12-11 / `2026.12-rc1`
- **Klasse:** `algorithm`
- **Symptom:** Kapitel 1.4 erzeugte bei Folgeaudits lange, frei umformulierte Geltungsbereichstexte (> 1.000 Zeichen), obwohl eine Änderungszusammenstellung keine Verbundänderungen meldete.
- **Ursache:** `Scan-Report` extrahierte Kapitel 1.4 nicht aus dem Vorbericht, die Dokumentklassifikation kannte `Zertifizierungsantrag` und `Aenderungszusammenstellung` nicht, und `stage_1_general.py` prüfte kein Zeichenlimit (`<= 800`).
- **Regressionstest:** `tests/test_bsi_review_regressions.py::test_err_001_scope_clamp_and_previous_report_anchor`

### ERR-002 — Fehlende Trennung Erst- vs. Re-Zertifizierung sowie leere Tabellen/Felder in Kapitel 1.8 und 1.10
- **Datum / Build:** 2026-12-11 / `2026.12-rc1`
- **Klasse:** `forgotten`
- **Symptom:** Re-Zertifizierungen erschienen unter `Zertifizierungsaudit`; Kapitel 1.8 (`formaleGrundlagen`) besaß keine Versionsangaben und Kapitel 1.10 (`toolbasierteUnterstuetzung`) keine strukturierte Vorbelegung für Tool-Einsatz und Kundenfreigabe.
- **Ursache:** `AUDIT_TYPE` unterschied Erst- und Re-Zertifizierung nicht; `master_report_template.json` ließ `Version / Edition, Datum` in 1.8 und die Tool-Felder in 1.10 leer.
- **Regressionstest:** `tests/test_bsi_review_regressions.py::test_err_002_audit_type_distinction_and_chapter1_defaults`

### ERR-003 — Stehengebliebene `Nein`-Antworten nach Sammel-AG-Aufteilung in Abschnitten mit mehreren Prüffragen
- **Datum / Build:** 2026-12-11 / `2026.12-rc1`
- **Klasse:** `mismatch`
- **Symptom:** Wurde eine Sammel-AG vollständig in Empfehlungen (`E`) aufgelöst, blieben in Abschnitten mit mehr als einer Compliance-Prüffrage (z. B. 3.3.1, 3.3.2, 3.4.6) `Nein`-Checkboxen neben reinen `E`-Verweisen stehen; zudem erzwangen die Stage-Schemas ein einzelnes Sammel-`finding`.
- **Ursache:** `ReportFinalizer._reference_chapters` korrigierte `Nein -> Ja` nur bei `len(compliance) == 1`, obwohl bei `not has_deviation` (null verbleibende Abweichungen im Abschnitt) zwingend keine Compliance-Frage auf `Nein` bleiben darf; die Schemas besaßen kein atomares `findings[]`-Array.
- **Regressionstest:** `tests/test_bsi_review_regressions.py::test_err_003_multi_question_demotion_and_atomic_findings`

### ERR-004 — Mehrdeutige Vollständigkeits-Relativierungen („im Wesentlichen / die wesentlichen …“) in Kapitel 3
- **Datum / Build:** 2026-12-11 / `2026.12-rc1`
- **Klasse:** `algorithm`
- **Symptom:** Formulierungen wie „die wesentlichen Anwendungen/Systeme/Verbindungen sind erfasst“ suggerierten gegenüber der Zertifizierungsstelle fehlende Zielobjekte.
- **Ursache:** Der Systemprompt benutzte selbst „im Wesentlichen erfüllt“, und es gab keinen Pre-Submission-Blocker gegen unbestimmte Mengenbegriffe in Kapitel 3.3–3.5.
- **Regressionstest:** `tests/test_bsi_review_regressions.py::test_err_004_ambiguous_completeness_wording_blocked`

### ERR-005 — Baustein- und Anforderungs-IDs mit Binnenleerzeichen (`OPS. 2 . 3`) wurden nicht erkannt
- **Datum / Build:** 2026-12-11 / `2026.12-rc1`
- **Klasse:** `data`
- **Symptom:** In Exporttabellen mit Leerzeichen gesetzte Kennungen wie `OPS. 2 . 3` fielen durch die Regex-Prüfung in `sheet_parser.py`, `ground_truth_mapper.py` und `stage_4_pruefplan.py`.
- **Ursache:** Fehlende deterministische Normalisierung führender BSI-Baustein-/Anforderungs-Präfixe vor dem Regex-Match.
- **Regressionstest:** `tests/test_bsi_review_regressions.py::test_err_005_spaced_baustein_and_requirement_ids_normalized`

### ERR-006 — Fehlende Baustein-Zähler & 3-Jahres-Tabellen in Kapitel 4.1, ungefilterte Übernahme nach 5.5.2 und konkateniertes Zielobjekt im DOCX
- **Datum / Build:** 2026-12-11 / `2026.12-rc1`
- **Klasse:** `forgotten` / `mismatch`
- **Symptom:** In Kapitel 4.1 fehlten `anzahlModellierteBausteine` und `anzahlZuPruefendeBausteine` sowie bei Zertifizierungsaudits die Vorplanung 4.1.2/4.1.3; `stage_5_vor_ort_audit.py` las alle drei Tabellen gleichzeitig ein; beim Übertrag der 5 JSON-Spalten in die 4-spaltige BSI-Word-Tabelle fehlte das Trennzeichen zwischen Kürzel und Name.
- **Ursache:** Unvollständiges Template/Stage-4-Modell, fehlender `audit_type`-Filter in `Chapter5Runner._generate_control_checklist` und fehlender deterministischer 5->4-Spalten-Formatter (`format_plan_zielobjekt`).
- **Regressionstest:** `tests/test_bsi_review_regressions.py::test_err_006_three_year_plan_counts_stage5_filter_and_zielobjekt_format`

### ERR-007 — Freitext statt Datum im Feld „Datum der letzten Managementbewertung“ (Kapitel 5.1)
- **Datum / Build:** 2026-12-11 / `2026.12-rc1`
- **Klasse:** `mismatch`
- **Symptom:** In Kapitel 5.1 stand ein allgemeiner Satz im Datumsfeld, obwohl in `ISMS.1.A12` ein konkretes Datum dokumentiert war.
- **Ursache:** Das Feld ist in `master_report_template.json` als `prose` modelliert, wurde weder aus `ISMS.1.A12` vorbelegt noch auf `DD.MM.YYYY` / `YYYY-MM-DD` validiert.
- **Regressionstest:** `tests/test_bsi_review_regressions.py::test_err_007_management_review_date_prefill_and_validation`

### ERR-008 — Widersprüche `Bewertung = Umgesetzt` neben `AG`, fehlender Auditor/Nachweis in 5.5.2 und unaufgelöste Querverweise in 5.6.2
- **Datum / Build:** 2026-12-11 / `2026.12-rc1`
- **Klasse:** `forgotten` / `blunder`
- **Symptom:** Vor-Ort-Abweichungen (`AG`) blieben neben `Bewertung = Umgesetzt` stehen; `auditor`, `pruefmethode` oder `auditfeststellung` blieben leer; 5.6.2 verwies pauschal auf „im Baustein nachgewiesen“ oder stufte nicht umgesetzte A.5-Maßnahmen (laut A.4 `Ja`) nur als `E` ein.
- **Ursache:** Keine Vorbelegung des Auditteamleiters in Stage 5, keine automatische Nachweis-Spiegelung 5.5.2 -> 5.6.2 und kein Gatekeeper in Backend/Editor.
- **Regressionstest:** `tests/test_bsi_review_regressions.py::test_err_008_onsite_checklist_consistency_and_mirroring`

### ERR-009 — Unbeantwortete Pflichtfrage 5.6.1 Q2 (`null`) und abgebrochener Satz in Kapitel 6 (`gesamteinschaetzung`)
- **Datum / Build:** 2026-12-11 / `2026.12-rc1`
- **Klasse:** `forgotten` / `blunder`
- **Symptom:** Frage 2 in 5.6.1 blieb auf `null` stehen, und ein unvollständiger Satz ohne Satzabschlusszeichen in Kapitel 6 gelangte in die Abgabe.
- **Ursache:** Weder deterministische Ableitung von 5.6.1 Q2 aus den verifizierten 5.6.2-Einträgen noch Pflichtfeld-/Satzabschluss-Prüfung vor dem Export.
- **Regressionstest:** `tests/test_bsi_review_regressions.py::test_err_009_unanswered_561_q2_derivation_and_chapter6_sentence_gate`

### ERR-010 — Kapitel 7.1 listete Upload-Daten, Formatdubletten, Vorberichte und pauschales „Initial eingereicht für Audit.“
- **Datum / Build:** 2026-12-11 / `2026.12-rc1`
- **Klasse:** `algorithm`
- **Symptom:** Tabelle 70 enthielt fortlaufende `A.0..A.N`-Nummern, `.xlsx`- und `.xlsx.pdf`-Zwillinge doppelt, den Vorjahres-Auditbericht, GCS-Uploadzeitstempel sowie bei Re-Zertifizierungen den Platzhalter „Initial eingereicht für Audit.“.
- **Ursache:** `stage_7_anhang.py` iterierte ungefiltert über `gcs_client.list_files()` ohne Dublettenbereinigung, Kopfdaten-Extraktion oder Abgleich mit Kapitel 7.1 des Vorberichts.
- **Regressionstest:** `tests/test_bsi_review_regressions.py::test_err_010_chapter_7_1_dedup_metadata_and_previous_diff`

### ERR-011 — Amtliche BSI-Vorlage V 3.0 mischt `<w14:checkbox>`-SDTs mit reinen Text-Glyphen und verschachtelt Tabellenzellen in `<w:sdt>`
- **Datum / Build:** 2026-12-11 / `2026.12-rc1`
- **Klasse:** `surprise`
- **Symptom:** Reine `<w14:checkbox>`-Befüllung lässt in Tabelle 50 (Zeilen 6–9) und Tabelle 51 (Zeile 6) der amtlichen BSI-Word-Vorlage V 3.0 die Checkboxen leer, und direktes `tr.findall("w:tc")` übersieht Wertzellen, die in `<w:sdt><w:sdtContent><w:tc>` gekapselt sind.
- **Ursache:** Uneinheitliche OpenXML-Auszeichnung innerhalb der amtlichen BSI-Musterdatei V 3.0.
- **Regressionstest:** `tests/test_bsi_review_regressions.py::test_err_011_docx_exporter_handles_mixed_checkboxes_cell_sdts_and_redline`

### ERR-012 — Volatiles Tagesdatum im Systemprompt, kalter Fan-out ohne Prefix-Warming und überschreibender Checker auf `gemini-4-argon`
- **Datum / Build:** 2026-12-11 / `2026.12-rc1`
- **Klasse:** `algorithm`
- **Symptom:** `Today's date` im globalen `system_instruction` invalidierte den Implicit Cache über Tagesgrenzen hinweg, parallele Calls liefen kalt los, `gemini-4-argon` verdoppelte zum 01.12.2026 den Preis, und `korrigierte_antwort` überschrieb die Maker-Antwort direkt.
- **Ursache:** Veraltetes Ein-Modell-Setup ohne Zwei-Rollen-Trennung (`gemini-4-hydrogen` / `gemini-4-neon`), ohne `run_pool`-Warmup und ohne unveränderliches Maker-Protokoll.
- **Regressionstest:** `tests/test_bsi_review_regressions.py::test_err_012_static_system_prompt_warm_pool_and_immutable_checker`
