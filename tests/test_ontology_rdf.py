import socket
import pytest

from gestaltdb.ontology import (
    Domain, OntologyError, OnlyRestriction, PropertyChainN, SelfRestriction, SubClassOf,
    Symmetric, Transitive, TYPE_PREDICATE, ValueRestriction,
)
from gestaltdb.ontology.adapters.rdf import RDFDocument, RDFImportLimits, import_rdf
from gestaltdb.ontology.model import _digest
from gestaltdb.reasoning.equality import EqualityScope, FunctionalProperty, SameAs
from gestaltdb.reasoning.identity import HasKey, InverseFunctionalProperty, resolve
from gestaltdb.reasoning import DatalogEngine, Fact, ReasoningLimits
from gestaltdb.reasoning.typed import TypedFact

pytest.importorskip("rdflib")
PREFIX = '@prefix ex: <urn:ex:> . @prefix owl: <http://www.w3.org/2002/07/owl#> . @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> . '
XSD = '@prefix xsd: <http://www.w3.org/2001/XMLSchema#> . '


def test_named_axioms_annotations_and_stable_iris():
    doc = RDFDocument(PREFIX + 'ex:A a owl:Class; rdfs:subClassOf ex:B; rdfs:label "A" . ex:p a owl:TransitiveProperty, owl:SymmetricProperty; rdfs:domain ex:A .')
    result = import_rdf(doc, ontology_id="urn:test")
    assert result.complete and result.annotation_count == 1
    assert set(result.ontology.axioms) == {SubClassOf("urn:ex:A", "urn:ex:B"), Domain("urn:ex:p", "urn:ex:A"), Transitive("urn:ex:p"), Symmetric("urn:ex:p")}
    assert result.compile().revision_id == result.ontology.revision_id


def test_offline_imports_are_explicit_deduplicated_and_cycle_safe(monkeypatch):
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("network access"))
    root = RDFDocument(PREFIX + '<urn:root> owl:imports <https://example.invalid/import> .')
    child = RDFDocument(PREFIX + '<urn:child> owl:imports <urn:root> . ex:A rdfs:subClassOf ex:B .')
    with pytest.raises(OntologyError, match="unresolved"):
        import_rdf(root, ontology_id="urn:root")
    result = import_rdf(root, ontology_id="urn:root", imports={"https://example.invalid/import": child})
    assert result.complete and len(result.ontology.axioms) == 1
    assert result.resolved_imports == ("https://example.invalid/import",)


def test_unsupported_logic_fails_or_reports_explicit_incompleteness():
    doc = RDFDocument(PREFIX + 'ex:A rdfs:subClassOf [ a owl:Restriction; owl:onProperty ex:p; owl:someValuesFrom ex:B ] . '
                      'ex:x a ex:Individual .')
    with pytest.raises(OntologyError):
        import_rdf(doc, ontology_id="urn:test")
    result = import_rdf(doc, ontology_id="urn:test", strict=False, limits=RDFImportLimits(max_diagnostics=1))
    assert not result.complete and result.unsupported_count > len(result.diagnostics) == 1
    with pytest.raises(OntologyError, match="incomplete"):
        result.compile()
    result.compile(allow_incomplete=True)


@pytest.mark.parametrize("statement", ['ex:A rdfs:subClassOf owl:Thing .', 'ex:p a owl:FunctionalProperty .', 'ex:a a ex:A .', 'ex:p rdfs:range <http://www.w3.org/2001/XMLSchema#string> .'])
def test_nonprofile_vocabulary_and_abox_are_rejected(statement):
    with pytest.raises(OntologyError):
        import_rdf(RDFDocument(PREFIX + statement), ontology_id="urn:test")


@pytest.mark.parametrize("limits,match", [(RDFImportLimits(max_bytes=10), "max_bytes"), (RDFImportLimits(max_triples=1), "max_triples")])
def test_parser_limits_fail_before_complete_import(limits, match):
    with pytest.raises(OntologyError, match=match):
        import_rdf(RDFDocument(PREFIX + 'ex:A rdfs:subClassOf ex:B . ex:B rdfs:subClassOf ex:C .'), ontology_id="urn:test", limits=limits)


def test_nt_xml_and_no_unsafe_parser_plugins():
    nt = RDFDocument('<urn:A> <http://www.w3.org/2000/01/rdf-schema#subClassOf> <urn:B> .', "nt")
    assert import_rdf(nt, ontology_id="urn:test").complete
    xml = RDFDocument('<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:rdfs="http://www.w3.org/2000/01/rdf-schema#"><rdf:Description rdf:about="urn:A"><rdfs:subClassOf rdf:resource="urn:B"/></rdf:Description></rdf:RDF>', "xml")
    assert import_rdf(xml, ontology_id="urn:test").complete
    for data in ('<!DOCTYPE x SYSTEM "file:///etc/passwd"><x/>', '<!ENTITY e "x"><x/>'):
        with pytest.raises(OntologyError, match="DTD"):
            import_rdf(RDFDocument(data, "xml"), ontology_id="urn:test")
    with pytest.raises(OntologyError):
        RDFDocument('{}', "json-ld")


IDENTITY_DOC = PREFIX + XSD + (
    'ex:Company a owl:Class . ex:Person a owl:Class . ex:Location a owl:Class . '
    'ex:registry a owl:ObjectProperty . ex:number a owl:ObjectProperty . '
    'ex:lei a owl:ObjectProperty, owl:InverseFunctionalProperty . '
    'ex:website a owl:ObjectProperty, owl:FunctionalProperty . '
    'ex:locatedIn a owl:ObjectProperty . ex:registeredIn a owl:ObjectProperty . ex:parent a owl:ObjectProperty . '
    'ex:Company owl:hasKey ( ex:registry ex:number ) . '
    'ex:ancestor owl:propertyChainAxiom ( ex:parent ex:parent ex:parent ) . '
    'ex:Person rdfs:subClassOf [ a owl:Restriction; owl:onProperty ex:locatedIn; owl:allValuesFrom ex:Location ] . '
    'ex:Company rdfs:subClassOf [ a owl:Restriction; owl:onProperty ex:registeredIn; owl:hasValue ex:EU ] . '
    'ex:Location rdfs:subClassOf [ a owl:Restriction; owl:onProperty ex:parent; owl:hasSelf "true"^^xsd:boolean ] .'
)


def test_identity_declarations_keys_chains_and_restrictions_import_separately():
    result = import_rdf(RDFDocument(IDENTITY_DOC), ontology_id="urn:test")
    assert result.complete
    assert result.identity_declarations == (
        FunctionalProperty('urn:ex:website'),
        HasKey('urn:ex:Company', ('urn:ex:number', 'urn:ex:registry'), membership=TYPE_PREDICATE),
        InverseFunctionalProperty('urn:ex:lei'),
    )
    assert {
        PropertyChainN(('urn:ex:parent', 'urn:ex:parent', 'urn:ex:parent'), 'urn:ex:ancestor'),
        OnlyRestriction('urn:ex:Person', 'urn:ex:locatedIn', 'urn:ex:Location'),
        ValueRestriction('urn:ex:Company', 'urn:ex:registeredIn', 'urn:ex:EU'),
        SelfRestriction('urn:ex:Location', 'urn:ex:parent'),
    } <= set(result.ontology.axioms)
    assert result.compile().revision_id == result.ontology.revision_id


def test_duplicate_identity_declarations_canonicalize_and_move_validation_revision():
    plain = import_rdf(RDFDocument(PREFIX + 'ex:A rdfs:subClassOf ex:B .'), ontology_id="urn:test")
    once = import_rdf(RDFDocument(PREFIX + 'ex:q a owl:ObjectProperty, owl:InverseFunctionalProperty . '
                                  'ex:A rdfs:subClassOf ex:B .'), ontology_id="urn:test")
    twice = import_rdf(RDFDocument(PREFIX + 'ex:q a owl:ObjectProperty . ex:q a owl:InverseFunctionalProperty . '
                                   'ex:q a owl:InverseFunctionalProperty . ex:A rdfs:subClassOf ex:B .'),
                       ontology_id="urn:test")
    assert once.identity_declarations == twice.identity_declarations == (InverseFunctionalProperty('urn:ex:q'),)
    assert once.validation_revision == twice.validation_revision
    assert once.validation_revision != plain.validation_revision
    assert plain.validation_revision == _digest(['rdf-validation-v1', plain.ontology.revision_id, []])


@pytest.mark.parametrize("statement,match", [
    ('ex:A rdfs:subClassOf [ a owl:Restriction; owl:onProperty ex:p; owl:someValuesFrom ex:B ] .', 'existential head'),
    ('ex:A rdfs:subClassOf [ a owl:Restriction; owl:allValuesFrom ex:B ] .', 'exactly one owl:onProperty'),
    ('ex:A rdfs:subClassOf [ a owl:Restriction; owl:onProperty ex:p; owl:onProperty ex:q; owl:allValuesFrom ex:B ] .',
     'exactly one owl:onProperty'),
    ('ex:A rdfs:subClassOf [ owl:onProperty ex:p; owl:allValuesFrom ex:B ] .', 'typed owl:Restriction'),
    ('ex:A rdfs:subClassOf [ a owl:Restriction; owl:onProperty ex:p; owl:allValuesFrom ex:B; owl:hasValue ex:c ] .',
     'exactly one of allValuesFrom'),
    ('ex:A rdfs:subClassOf [ a owl:Restriction; owl:onProperty ex:p; owl:hasValue "x" ] .', 'named individual IRI'),
    ('ex:A rdfs:subClassOf [ a owl:Restriction; owl:onProperty ex:p; owl:hasSelf "false"^^xsd:boolean ] .', 'hasSelf'),
    ('ex:A rdfs:subClassOf [ a owl:Restriction; owl:onProperty ex:p; owl:allValuesFrom owl:Thing ] .', 'builtin vocabulary'),
    ('[ a owl:Restriction; owl:onProperty ex:p; owl:allValuesFrom ex:B ] rdfs:subClassOf ex:A .', 'superclass of a named class'),
    ('[ a owl:Restriction; owl:onProperty ex:p; owl:allValuesFrom ex:B ] .', 'unused restriction node'),
])
def test_malformed_restriction_forms_fail_closed(statement, match):
    with pytest.raises(OntologyError, match=match):
        import_rdf(RDFDocument(PREFIX + XSD + statement), ontology_id="urn:test")


@pytest.mark.parametrize("statement,match", [
    ('[] owl:hasKey ( ex:p ) .', 'named classes'),
    ('ex:Company owl:hasKey ( ex:p ) .', 'requires a declared class'),
    ('ex:Company a owl:Class . ex:Company owl:hasKey ( ex:p ) .', 'declared owl:ObjectProperty components'),
    ('ex:Company a owl:Class . ex:p a owl:ObjectProperty . ex:Company owl:hasKey ( ex:p ex:p ) .', 'distinct'),
    ('ex:Company a owl:Class . ex:Company owl:hasKey () .', 'at least one property'),
    ('ex:p a owl:FunctionalProperty .', 'declared owl:ObjectProperty IRI'),
])
def test_malformed_identity_declarations_fail_closed(statement, match):
    with pytest.raises(OntologyError, match=match):
        import_rdf(RDFDocument(PREFIX + statement), ontology_id="urn:test")


def test_imported_inverse_functional_declaration_drives_resolution():
    result = import_rdf(RDFDocument(PREFIX + 'ex:lei a owl:ObjectProperty, owl:InverseFunctionalProperty .'),
                        ontology_id="urn:test")
    assert result.identity_declarations == (InverseFunctionalProperty('urn:ex:lei'),)
    facts = [TypedFact('urn:ex:lei', (x, 'ID')) for x in 'ab']
    report = resolve(facts, result.identity_declarations, scope=EqualityScope('snapshot'))
    assert report.matches and report.matches[0].link == SameAs('a', 'b')
    assert not report.inferred


def test_imported_key_consumes_compiled_rdf_type_facts():
    result = import_rdf(RDFDocument(IDENTITY_DOC + 'ex:Bank rdfs:subClassOf ex:Company .'),
                        ontology_id='urn:test')
    inputs = [Fact(x, p, value) for x in ('a', 'b') for p, value in (
        (TYPE_PREDICATE, 'urn:ex:Bank'), ('urn:ex:registry', 'R'), ('urn:ex:number', '1'))]
    closure = DatalogEngine().evaluate(result.compile().program, inputs, limits=ReasoningLimits())
    facts = [TypedFact(f.predicate, (f.subject, f.object)) for f in closure.facts]
    match, = resolve(facts, result.identity_declarations, scope=EqualityScope('snapshot')).matches
    assert isinstance(match.declaration, HasKey)
    assert match.link == SameAs('a', 'b')


@pytest.mark.parametrize('statement', [
    'ex:named a owl:Restriction .',
    'ex:p a "http://www.w3.org/2002/07/owl#FunctionalProperty", owl:ObjectProperty .',
    'ex:p a owl:ObjectProperty, owl:DatatypeProperty, owl:FunctionalProperty .',
    'ex:A rdfs:subClassOf [ a owl:Restriction; owl:onProperty ex:p, ex:q; owl:hasValue ex:v ] .',
    'ex:A rdfs:subClassOf [ a owl:Restriction; owl:onProperty ex:p; owl:hasValue ex:v; owl:hasSelf true ] .',
    'ex:A rdfs:subClassOf [ a owl:Restriction; owl:onProperty ex:p; owl:hasValue ex:v; owl:minCardinality 1 ] .',
    'ex:p a owl:DatatypeProperty . ex:A rdfs:subClassOf [ a owl:Restriction; owl:onProperty ex:p; owl:hasValue ex:v ] .',
])
def test_unsupported_forms_do_not_leave_approximate_axioms_in_partial_import(statement):
    doc = RDFDocument(PREFIX + statement + ' ex:X rdfs:subClassOf ex:Y .')
    with pytest.raises(OntologyError):
        import_rdf(doc, ontology_id='urn:test')
    partial = import_rdf(doc, ontology_id='urn:test', strict=False)
    assert not partial.complete and partial.diagnostics
    assert not partial.identity_declarations
    assert partial.ontology.axioms == (SubClassOf('urn:ex:X', 'urn:ex:Y'),)
