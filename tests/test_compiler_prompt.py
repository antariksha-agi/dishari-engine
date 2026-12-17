"""The compiler's REGISTRY section is generated from the live registry, not a hand-copied list."""

from dishari import compiler, registry


def _registry_lines(prompt):
    section = prompt[len(compiler.PROMPT_HEAD):len(prompt) - len(compiler.PROMPT_TAIL)]
    return section.splitlines()


def _line_for(lines, name):
    matches = [line for line in lines if line.startswith(f"- {name}: ")]
    assert len(matches) == 1, (name, matches)
    return matches[0]


def test_prompt_is_head_generated_section_tail():
    prompt = compiler.system_prompt(registry.load())
    assert prompt.startswith(compiler.PROMPT_HEAD) and prompt.endswith(compiler.PROMPT_TAIL)
    assert compiler.PROMPT_VERSION == "p6"


def test_every_registry_field_appears_with_type_unit_and_label():
    data = registry.load()
    lines = _registry_lines(compiler.system_prompt(data))
    for name, metadata in data["fields"].items():
        line = _line_for(lines, name)
        assert f": {metadata['type']}" in line
        assert metadata["label"] in line
        if metadata.get("unit"):
            assert metadata["unit"].replace("_", " ") in line
        for value in metadata.get("allowed_values", []):
            assert str(value) in line
    for namespace in data["document_fields"]:
        _line_for(lines, f"{namespace}.<document>")
    for document in data["documents"]:
        assert document in _line_for(lines, "holds.<document>") or any(
            line.startswith("Documents:") and document in line for line in lines)


def test_computed_fields_are_described_as_book_level_totals():
    data = registry.load()
    computed = {name: m for name, m in data["fields"].items() if m.get("computed_by") == "book_prepass"}
    assert {"farmer_total_sanctioned_inr", "parcel_top_sanction", "group_total_sanctioned_inr"} <= set(computed)
    lines = _registry_lines(compiler.system_prompt(data))
    heading = lines.index(compiler.BOOK_LEVEL_HEADING)
    for name, metadata in computed.items():
        line = _line_for(lines, name)
        assert lines.index(line) > heading  # listed under the book-level heading
        assert "book-level total:" in line
        assert metadata["of"] in line and f"same {metadata['group_by']}" in line
    assert ("book-level total: sum of sanctioned_limit_inr over all accounts with the same person_key"
            in _line_for(lines, "farmer_total_sanctioned_inr"))
    # Per-account fields are not under the heading and not called totals.
    for name in ("sanctioned_limit_inr", "loan_amount_requested"):
        line = _line_for(lines, name)
        assert lines.index(line) < heading and "book-level" not in line


def test_same_registry_gives_identical_prompt():
    assert compiler.system_prompt(registry.load()) == compiler.system_prompt(registry.load())
    assert compiler.system_prompt() == compiler.system_prompt(registry.load())
