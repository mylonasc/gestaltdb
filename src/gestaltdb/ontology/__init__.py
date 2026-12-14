"""Immutable named-entity ontology axioms and standalone rule compilation.

Import axioms from ``gestaltdb.ontology.model`` and ``compile_ontology`` from
``gestaltdb.ontology.compiler``. This is the selected ``gestalt-core-v1``
fragment, not full RDFS or OWL support. No graph catalog is read or changed.
"""

from .compiler import CompiledOntology, CompiledSchemaCache, RuleOrigin, compile_ontology
from .model import (
    ClassifyFromSelf, ClassifyFromValue, Domain, EquivalentClasses, EquivalentProperties,
    IntersectionSubClassOf, InverseOf, Ontology, OntologyError, OnlyRestriction, PROFILE,
    PropertyChain, PropertyChainN, Range, Reflexive, SelfRestriction, SubClassOf, SubPropertyOf,
    Symmetric, Transitive, UnionSubClassOf, ValueRestriction, TYPE_PREDICATE,
)

__all__ = [
    "CompiledOntology", "CompiledSchemaCache", "RuleOrigin", "compile_ontology", "Ontology", "OntologyError",
    "PROFILE", "TYPE_PREDICATE", "SubClassOf", "SubPropertyOf", "EquivalentClasses",
    "EquivalentProperties", "Domain", "Range", "InverseOf", "Symmetric", "Transitive",
    "PropertyChain", "PropertyChainN", "IntersectionSubClassOf", "UnionSubClassOf", "Reflexive",
    "OnlyRestriction", "ValueRestriction", "SelfRestriction", "ClassifyFromValue", "ClassifyFromSelf",
]
