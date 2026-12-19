"""Strict, bounded offline TBox import. No URL/file fetch or implicit imports.

RDFLib is imported only when parsing; install ``gestaltdb[rdf]``. JSON-LD and
arbitrary parser plugins are intentionally not exposed, since they may fetch
remote contexts. RDF/XML DTD/entity declarations are rejected before parsing.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Mapping
from urllib.parse import urlsplit

from ..compiler import compile_ontology
from ..model import (
    Domain, EquivalentClasses, EquivalentProperties, IntersectionSubClassOf, InverseOf, Ontology,
    OntologyError, OnlyRestriction, PropertyChain, PropertyChainN, Range, Reflexive, SelfRestriction,
    SubClassOf, SubPropertyOf, Symmetric, Transitive, TYPE_PREDICATE, UnionSubClassOf, ValueRestriction, _digest,
)
from ...reasoning.equality import FunctionalProperty
from ...reasoning.identity import HasKey, InverseFunctionalProperty


_FORMATS = {"turtle", "nt", "xml"}
_RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
_RDFS = "http://www.w3.org/2000/01/rdf-schema#"
_OWL = "http://www.w3.org/2002/07/owl#"
_XSD = "http://www.w3.org/2001/XMLSchema#"


def _declaration_signature(declaration) -> list:
    """Canonical, JSON-stable signature for an identity declaration."""
    kind = type(declaration).__name__
    if kind == "HasKey":
        return [kind, declaration.class_name, list(declaration.properties), declaration.membership]
    return [kind, declaration.property]


@dataclass(frozen=True)
class RDFDocument:
    data: str | bytes
    format: str = "turtle"

    def __post_init__(self):
        if not isinstance(self.data, (str, bytes)) or self.format not in _FORMATS:
            raise OntologyError("RDF documents require text/bytes and turtle, nt or xml format")


@dataclass(frozen=True)
class RDFImportLimits:
    max_bytes: int = 1_048_576
    max_triples: int = 10_000
    max_documents: int = 32
    max_diagnostics: int = 100

    def __post_init__(self):
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise OntologyError(f"{name} must be a positive integer")


@dataclass(frozen=True)
class DisjointProperties:
    """Canonical validation pair and the RDF documents asserting it."""

    pair: tuple[str, str]
    documents: tuple[str, ...]

    @property
    def axiom_id(self) -> str:
        return _digest(['propertyDisjointWith-v1', self.pair])


@dataclass(frozen=True)
class RDFImportResult:
    ontology: Ontology
    unsupported_count: int
    diagnostics: tuple[str, ...]
    resolved_imports: tuple[str, ...]
    annotation_count: int
    property_constraints: tuple[DisjointProperties, ...] = ()
    identity_declarations: tuple[InverseFunctionalProperty | FunctionalProperty | HasKey, ...] = ()

    @property
    def validation_revision(self) -> str:
        """Identify the entailment ontology plus validation and identity constraints."""
        payload = ['rdf-validation-v1', self.ontology.revision_id,
                   [c.axiom_id for c in self.property_constraints]]
        if self.identity_declarations:
            payload.append([_digest(['rdf-identity-v1', _declaration_signature(d)])
                            for d in self.identity_declarations])
        return _digest(payload)

    def validation_suite(self):
        from ...reasoning.validation import ValidationSuite

        if not self.complete:
            raise OntologyError('validation requires a complete RDF import')
        return ValidationSuite(TYPE_PREDICATE, disjoint_properties=tuple(
            c.pair for c in self.property_constraints))

    def validation_refs(self):
        from ...reasoning.adapters.conflicts import AxiomRef

        if not self.complete:
            raise OntologyError('validation requires a complete RDF import')
        revision = self.validation_revision
        return tuple(AxiomRef('disjoint-properties', c.pair, c.axiom_id, revision)
                     for c in self.property_constraints)

    @property
    def complete(self):
        return self.unsupported_count == 0

    def compile(self, *, allow_incomplete: bool = False):
        if not self.complete and not allow_incomplete:
            raise OntologyError("incomplete RDF import requires explicit allow_incomplete=True")
        return compile_ontology(self.ontology)


def _absolute(value):
    return isinstance(value, str) and bool(urlsplit(value).scheme) and not any(c.isspace() or ord(c) < 32 for c in value)


def import_rdf(
    document: RDFDocument, *, ontology_id: str,
    imports: Mapping[str, RDFDocument] | None = None,
    strict: bool = True, limits: RDFImportLimits = RDFImportLimits(),
) -> RDFImportResult:
    """Import named entailment axioms plus validation and identity declarations.

    Entailment axioms include named subclass/subproperty forms, chains of two
    to eight links and blank-node ``owl:Restriction`` superclass nodes with
    exactly one ``owl:onProperty`` and one of ``allValuesFrom``, ``hasValue``
    (named IRI) or ``hasSelf "true"``. Functional/inverse-functional
    declarations on declared object properties and ``owl:hasKey`` collections
    are returned as explicit ``identity_declarations``, never as entailment
    axioms.
    ``ontology_id`` is an absolute base IRI. ``imports`` is a caller-supplied
    in-memory resolver, not a URL loader. Permissive mode reports incompleteness.
    Limits count cumulative document bytes and parser add attempts, even duplicates.
    They are not a process-memory sandbox for arbitrary parser code or inputs.
    """
    if not isinstance(document, RDFDocument) or not isinstance(limits, RDFImportLimits):
        raise OntologyError("explicit RDFDocument and RDFImportLimits required")
    if not isinstance(strict, bool) or not _absolute(ontology_id):
        raise OntologyError("strict must be bool and ontology_id an absolute IRI")
    resolver = dict(imports or {})
    if any(not _absolute(key) or not isinstance(value, RDFDocument) for key, value in resolver.items()):
        raise OntologyError("imports must map absolute IRIs to in-memory RDFDocument values")
    try:
        import rdflib
    except ImportError as exc:
        raise ImportError("RDF import requires gestaltdb[rdf]") from exc

    counters = {"bytes": 0, "triples": 0, "unsupported": 0, "annotations": 0}
    diagnostics, axioms, resolved = [], [], set()
    object_properties = set()
    non_object_properties = set()
    declared_classes = set()
    identity_types: dict = {}
    key_declarations: dict = {}
    disjoint = {}
    restrictions = []

    def unsupported(message):
        counters["unsupported"] += 1
        if strict:
            raise OntologyError(message)
        if len(diagnostics) < limits.max_diagnostics:
            diagnostics.append(message)

    class BoundedGraph(rdflib.Graph):
        def add(self, triple):
            counters["triples"] += 1
            if counters["triples"] > limits.max_triples:
                raise OntologyError("RDF import exceeded max_triples")
            return super().add(triple)

        def addN(self, quads):
            raise OntologyError("RDF quad ingestion is not supported")

    def named(term):
        if not isinstance(term, rdflib.URIRef) or not _absolute(str(term)):
            raise OntologyError("logical axiom terms must be absolute named IRIs")
        value = str(term)
        if value.startswith((_RDF, _RDFS, _OWL, _XSD)):
            raise OntologyError("builtin vocabulary terms have semantics outside gestalt-core-v1")
        return value

    binary = {
        _RDFS + "subClassOf": SubClassOf, _RDFS + "subPropertyOf": SubPropertyOf,
        _OWL + "equivalentClass": EquivalentClasses, _OWL + "equivalentProperty": EquivalentProperties,
        _RDFS + "domain": Domain, _RDFS + "range": Range, _OWL + "inverseOf": InverseOf,
    }
    annotation_predicates = {_RDFS + "label", _RDFS + "comment", _OWL + "versionInfo", _OWL + "versionIRI"}
    declarations = {_OWL + "Class", _RDFS + "Class", _OWL + "ObjectProperty", _RDF + "Property", _OWL + "Ontology"}
    pending = [(ontology_id, document)]
    visited = set()
    while pending:
        iri, source = pending.pop()
        if iri in visited:
            continue
        if len(visited) >= limits.max_documents:
            raise OntologyError("RDF import exceeded max_documents")
        visited.add(iri)
        try:
            data = source.data.encode("utf-8") if isinstance(source.data, str) else source.data
        except UnicodeEncodeError as exc:
            raise OntologyError("invalid RDF Unicode input") from exc
        counters["bytes"] += len(data)
        if counters["bytes"] > limits.max_bytes:
            raise OntologyError("RDF import exceeded max_bytes")
        # XML encodings can otherwise hide declarations from a byte-level check.
        if source.format == "xml":
            try:
                data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise OntologyError("XML input must be UTF-8") from exc
            if b"\x00" in data or re.search(br"<!\s*(DOCTYPE|ENTITY)\b", data, re.IGNORECASE):
                raise OntologyError("XML DTD/entities and non-UTF-8 encodings are not supported")
        graph = BoundedGraph()
        try:
            graph.parse(data=data, format=source.format, publicID=iri)
        except OntologyError:
            raise
        except Exception as exc:
            raise OntologyError(f"invalid RDF document at {iri}") from exc
        def read_list(head, what):
            members, seen, node = [], set(), head
            nil = rdflib.URIRef(_RDF + "nil")
            first, rest = rdflib.URIRef(_RDF + "first"), rdflib.URIRef(_RDF + "rest")
            while node != nil:
                if not isinstance(node, rdflib.BNode) or node in seen or len(members) >= 64:
                    raise OntologyError(f"malformed {what} collection")
                seen.add(node)
                heads = list(graph.objects(node, first))
                tails = list(graph.objects(node, rest))
                if len(heads) != 1 or len(tails) != 1:
                    raise OntologyError(f"malformed {what} collection")
                members.append(heads[0])
                node = tails[0]
            return members

        constructs: dict = {}
        used_constructs: set = set()
        chain_subjects: set = set()
        for s, p, o in sorted(graph, key=lambda triple: tuple(str(value) for value in triple)):
            predicate = str(p)
            if predicate not in (_OWL + "intersectionOf", _OWL + "unionOf",
                                 _OWL + "propertyChainAxiom", _OWL + "hasKey"):
                continue
            try:
                if predicate in (_OWL + "intersectionOf", _OWL + "unionOf"):
                    if not isinstance(s, rdflib.BNode):
                        raise OntologyError("class collection subjects must be blank nodes")
                    if s in constructs:
                        raise OntologyError("duplicate collection definition")
                    members = [named(term) for term in read_list(o, "class collection")]
                    if len(members) < 2:
                        raise OntologyError("class collections require at least two members")
                    constructs[s] = ("intersection" if predicate.endswith("intersectionOf") else "union", members)
                    continue
                if predicate == _OWL + "hasKey":
                    if isinstance(s, rdflib.BNode):
                        raise OntologyError("owl:hasKey subjects must be named classes")
                    members = [named(term) for term in read_list(o, "key collection")]
                    if not members:
                        raise OntologyError("keys require at least one property")
                    if len(set(members)) != len(members):
                        raise OntologyError("key properties must be distinct")
                    key_declarations.setdefault((named(s), tuple(members)), set()).add(iri)
                    continue
                if s in constructs:
                    raise OntologyError("duplicate property chain definition")
                props = [named(term) for term in read_list(o, "property chain")]
                if not 2 <= len(props) <= 8:
                    raise OntologyError("property chains must combine two to eight properties")
                subject = named(s)
                if subject in chain_subjects:
                    raise OntologyError("duplicate property chain definition")
                chain_subjects.add(subject)
                if len(props) == 2:
                    axioms.append(PropertyChain(props[0], props[1], subject))
                else:
                    axioms.append(PropertyChainN(tuple(props), subject))
            except OntologyError as exc:
                if strict:
                    raise
                unsupported(str(exc))
        restriction_defs: dict = {}
        invalid_restrictions = set()
        restriction_facets = {_OWL + facet for facet in ('onProperty', 'someValuesFrom',
                              'allValuesFrom', 'hasValue', 'hasSelf')}
        for s, p, o in sorted(graph, key=lambda triple: tuple(str(value) for value in triple)):
            predicate = str(p)
            if (predicate == TYPE_PREDICATE and isinstance(o, rdflib.URIRef)
                    and str(o) == _OWL + "Restriction"):
                if isinstance(s, rdflib.BNode):
                    restriction_defs.setdefault(s, {})["marked"] = True
                else:
                    unsupported('owl:Restriction subjects must be blank nodes')
                continue
            if predicate not in restriction_facets:
                continue
            definition = restriction_defs.setdefault(s, {})
            try:
                if not isinstance(s, rdflib.BNode):
                    raise OntologyError("restriction facets require blank node subjects")
                if predicate == _OWL + "onProperty":
                    if "property" in definition:
                        raise OntologyError("restriction requires exactly one owl:onProperty")
                    definition["property"] = named(o)
                elif predicate == _OWL + "someValuesFrom":
                    raise OntologyError("someValuesFrom has an existential head outside positive Horn")
                elif predicate in (_OWL + "allValuesFrom", _OWL + "hasValue"):
                    facet = "allValuesFrom" if predicate.endswith("allValuesFrom") else "hasValue"
                    if any(k in definition for k in ("allValuesFrom", "hasValue", "hasSelf")):
                        raise OntologyError("restriction must declare exactly one of allValuesFrom, hasValue or hasSelf")
                    if facet == "hasValue" and not isinstance(o, rdflib.URIRef):
                        raise OntologyError("hasValue requires a named individual IRI")
                    definition[facet] = named(o)
                else:
                    if any(k in definition for k in ("allValuesFrom", "hasValue", "hasSelf")):
                        raise OntologyError("restriction must declare exactly one of allValuesFrom, hasValue or hasSelf")
                    if not (isinstance(o, rdflib.Literal) and o.datatype == rdflib.URIRef(_XSD + "boolean")
                            and o.value is True):
                        raise OntologyError('hasSelf requires "true"^^xsd:boolean')
                    definition["hasSelf"] = True
            except OntologyError as exc:
                invalid_restrictions.add(s)
                unsupported(str(exc))
        # Do not compile a supported subset of a malformed restriction node.
        for node in restriction_defs:
            for p, o in graph.predicate_objects(node):
                if (str(p) not in restriction_facets | annotation_predicates | {_RDFS + 'subClassOf'}
                        and not (str(p) == TYPE_PREDICATE and isinstance(o, rdflib.URIRef)
                                 and str(o) == _OWL + 'Restriction')):
                    invalid_restrictions.add(node)
                    unsupported(f'unsupported restriction statement: {p.n3()} {o.n3()}')
        for s, p, o in sorted(graph, key=lambda triple: tuple(str(value) for value in triple)):
            predicate, value = str(p), str(o)
            if predicate in (_RDF + "first", _RDF + "rest",
                             _OWL + "intersectionOf", _OWL + "unionOf", _OWL + "propertyChainAxiom",
                             _OWL + "hasKey", _OWL + "onProperty", _OWL + "someValuesFrom",
                             _OWL + "allValuesFrom", _OWL + "hasValue", _OWL + "hasSelf"):
                continue
            if predicate == TYPE_PREDICATE and isinstance(o, rdflib.URIRef) and value == _OWL + "Restriction":
                continue
            if predicate in annotation_predicates:
                counters["annotations"] += 1
                continue
            if predicate == _OWL + "imports":
                if not isinstance(o, rdflib.URIRef) or not _absolute(value) or value not in resolver:
                    # A cycle to the root is already resolved without fetching.
                    if value in visited and isinstance(o, rdflib.URIRef):
                        continue
                    unsupported(f"unresolved offline import: {value}")
                else:
                    resolved.add(value)
                    pending.append((value, resolver[value]))
                continue
            try:
                if predicate == TYPE_PREDICATE and not isinstance(o, rdflib.URIRef):
                    raise OntologyError('rdf:type requires a named class IRI')
                if predicate == _OWL + 'propertyDisjointWith':
                    pair = tuple(sorted((named(s), named(o))))
                    if pair[0] == pair[1]:
                        raise OntologyError('disjoint properties must be distinct')
                    disjoint.setdefault(pair, set()).add(iri)
                elif predicate in binary and not isinstance(s, rdflib.BNode) and not isinstance(o, rdflib.BNode):
                    axioms.append(binary[predicate](named(s), named(o)))
                elif predicate == _RDFS + "subClassOf" and isinstance(s, rdflib.BNode):
                    if s in restriction_defs:
                        raise OntologyError("restriction nodes must be the superclass of a named class "
                                           "in this profile")
                    construct = constructs.get(s)
                    if construct is not None:
                        used_constructs.add(s)
                        members = construct[1]
                        if construct[0] == "intersection":
                            axioms.append(IntersectionSubClassOf(tuple(members), named(o)))
                        else:
                            axioms.append(UnionSubClassOf(tuple(members), named(o)))
                        continue
                    raise OntologyError(f"unsupported blank subject: {s.n3()}")
                elif predicate == _RDFS + "subClassOf" and isinstance(o, rdflib.BNode):
                    if o in invalid_restrictions:
                        used_constructs.add(o)
                        continue
                    construct = constructs.get(o)
                    if construct is not None:
                        used_constructs.add(o)
                        if construct[0] == "intersection":
                            axioms.extend(SubClassOf(named(s), member) for member in construct[1])
                        else:
                            raise OntologyError("disjunctive superclass is not Horn; union belongs on the left")
                        continue
                    restriction = restriction_defs.get(o)
                    if restriction is None:
                        raise OntologyError(f"unsupported blank superclass: {o.n3()}")
                    used_constructs.add(o)
                    if not restriction.get("marked"):
                        raise OntologyError("restriction nodes must be typed owl:Restriction")
                    fillers = [kind for kind in ("allValuesFrom", "hasValue", "hasSelf") if kind in restriction]
                    if "property" not in restriction or len(fillers) != 1:
                        raise OntologyError("restriction requires exactly one owl:onProperty "
                                           "and exactly one of allValuesFrom, hasValue or hasSelf")
                    subject_class, prop = named(s), restriction["property"]
                    if fillers[0] == "allValuesFrom":
                        restrictions.append(OnlyRestriction(subject_class, prop, restriction["allValuesFrom"]))
                    elif fillers[0] == "hasValue":
                        restrictions.append(ValueRestriction(subject_class, prop, restriction["hasValue"]))
                    else:
                        restrictions.append(SelfRestriction(subject_class, prop))
                elif predicate in binary:
                    axioms.append(binary[predicate](named(s), named(o)))
                elif predicate == _RDF + "type" and value in {_OWL + "TransitiveProperty", _OWL + "SymmetricProperty"}:
                    axioms.append((Transitive if value == _OWL + "TransitiveProperty" else Symmetric)(named(s)))
                elif predicate == _RDF + "type" and value == _OWL + "ReflexiveProperty":
                    raise OntologyError("unscoped reflexivity is not supported; declare an explicit scoped form")
                elif (predicate == _RDF + "type" and isinstance(o, rdflib.URIRef)
                      and value in {_OWL + "DatatypeProperty", _OWL + "AnnotationProperty"}):
                    non_object_properties.add(named(s))
                    raise OntologyError(f"unsupported property kind: {value}")
                elif predicate == _RDF + "type" and value in {_OWL + "FunctionalProperty",
                                                              _OWL + "InverseFunctionalProperty"}:
                    declared_property = named(s)
                    identity_types.setdefault(declared_property, set()).add(
                        "functional" if value == _OWL + "FunctionalProperty" else "inverse")
                elif predicate == _RDF + "type" and value in declarations:
                    if value == _OWL + 'ObjectProperty':
                        if not isinstance(o, rdflib.URIRef):
                            raise OntologyError('expected named object property declaration')
                        object_properties.add(named(s))
                    elif isinstance(s, rdflib.BNode) and s in constructs:
                        used_constructs.add(s)
                    else:
                        if value in (_OWL + "Class", _RDFS + "Class"):
                            declared_classes.add(named(s))
                        else:
                            named(s)
                else:
                    unsupported(f"unsupported RDF statement: {s.n3()} {p.n3()} {o.n3()}")
            except OntologyError as exc:
                if strict:
                    raise
                # Avoid double counting unsupported()'s permissive branch.
                unsupported(str(exc))
        for leftover in sorted(constructs, key=str):
            if leftover not in used_constructs:
                unsupported(f"unused class collection: {leftover.n3()}")
        for leftover in sorted(restriction_defs, key=str):
            if leftover not in used_constructs:
                unsupported(f"unused restriction node: {leftover.n3()}")
    for restriction in restrictions:
        if restriction.property in non_object_properties:
            unsupported(f'restriction requires an object property: {restriction.property}')
        else:
            axioms.append(restriction)
    object_properties.difference_update(non_object_properties)
    identity_declarations: list = []
    for prop, kinds in sorted(identity_types.items()):
        if prop not in object_properties:
            unsupported(f"functional property declarations require a declared owl:ObjectProperty IRI: {prop}")
            continue
        if "inverse" in kinds:
            identity_declarations.append(InverseFunctionalProperty(prop))
        if "functional" in kinds:
            identity_declarations.append(FunctionalProperty(prop))
    for (class_iri, members), _origins in sorted(key_declarations.items()):
        if class_iri not in declared_classes:
            unsupported(f"owl:hasKey requires a declared class: {class_iri}")
            continue
        missing = [prop for prop in members if prop not in object_properties]
        if missing:
            unsupported(f"owl:hasKey requires declared owl:ObjectProperty components: {', '.join(missing)}")
            continue
        identity_declarations.append(HasKey(class_iri, members, membership=TYPE_PREDICATE))
    identity_declarations = sorted(set(identity_declarations),
                                   key=lambda d: str(_declaration_signature(d)))
    constraints = []
    for pair, origins in sorted(disjoint.items()):
        if not object_properties.issuperset(pair):
            unsupported(f'propertyDisjointWith requires two declared owl:ObjectProperty IRIs: {pair}')
            continue
        constraints.append(DisjointProperties(pair, tuple(sorted(origins))))
    return RDFImportResult(Ontology(ontology_id, axioms), counters["unsupported"], tuple(diagnostics),
                           tuple(sorted(resolved)), counters["annotations"], tuple(constraints),
                           tuple(identity_declarations))
