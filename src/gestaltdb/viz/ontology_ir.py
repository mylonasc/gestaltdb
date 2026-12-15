"""Offline ``VizGraph`` builder for ontology revisions (stdlib only).

Classes and properties become ``class``/``property``/``term`` nodes;
binary axioms become single typed edges; n-ary axioms (property chains,
intersections, restrictions) become explicit ``axiom`` nodes so no premise
is silently dropped. Deterministic ids and caps follow the shared
``VizGraph.from_nodes_edges`` contract.
"""

from __future__ import annotations

from typing import Any, Mapping


def ontology_graph(
    ontology: Any,
    *,
    max_nodes: int = 2000,
    max_edges: int = 5000,
    absolute_max_nodes: int | None = None,
    absolute_max_edges: int | None = None,
    meta: Mapping[str, Any] | None = None,
) -> Any:
    """Build a hierarchy graph from an ``Ontology`` revision.

    Classes and properties become ``class``/``property``/``term`` nodes;
    binary axioms (subclass, subproperty, equivalence, domain, range,
    inverses, characteristics) become single typed edges; n-ary axioms
    (property chains, intersections) become explicit ``axiom`` nodes so no
    premise is silently dropped. Union members each imply the superclass,
    so they stay direct edges.
    """
    from .ir import VizGraph

    axioms = getattr(ontology, "axioms", None)
    if axioms is None:
        raise TypeError("ontology must expose .axioms (Ontology)")
    try:
        axiom_list = list(axioms)
    except TypeError as exc:
        raise TypeError("ontology axioms must be iterable") from exc

    roles: dict[str, set[str]] = {}
    node_values: dict[str, dict[str, Any]] = {}
    edge_values: list[dict[str, Any]] = []

    def tag(term: str, role: str) -> None:
        roles.setdefault(str(term), set()).add(role)

    def add_edge(source: str, target: str, edge_type: str, properties: Mapping[str, Any] | None = None) -> None:
        payload = {"type": edge_type}
        if properties:
            payload.update(dict(properties))
        edge_values.append({
            "id": f"{source} | {edge_type} | {target} | {len(edge_values)}",
            "source": str(source),
            "target": str(target),
            "properties": payload,
        })

    def reify(axiom_id: str, axiom_name: str, statement: str) -> None:
        node_values[axiom_id] = {
            "id": axiom_id, "labels": ["axiom"], "shape": "square",
            "properties": {"kind": "axiom", "axiom": axiom_name,
                           "statement": statement, "label": statement},
        }

    for axiom in axiom_list:
        name = type(axiom).__name__
        get = lambda field: getattr(axiom, field, None)  # noqa: E731
        if name == "SubClassOf":
            sub, sup = str(get("subclass")), str(get("superclass"))
            tag(sub, "class")
            tag(sup, "class")
            add_edge(sub, sup, "rdfs:subClassOf", {"axiom": name})
        elif name == "SubPropertyOf":
            sub, sup = str(get("subproperty")), str(get("superproperty"))
            tag(sub, "property")
            tag(sup, "property")
            add_edge(sub, sup, "rdfs:subPropertyOf", {"axiom": name})
        elif name == "EquivalentClasses":
            left, right = str(get("left")), str(get("right"))
            tag(left, "class")
            tag(right, "class")
            add_edge(left, right, "owl:equivalentClass", {"axiom": name, "symmetric": True})
        elif name == "EquivalentProperties":
            left, right = str(get("left")), str(get("right"))
            tag(left, "property")
            tag(right, "property")
            add_edge(left, right, "owl:equivalentProperty", {"axiom": name, "symmetric": True})
        elif name == "Domain":
            prop, cls = str(get("property")), str(get("class_id"))
            tag(prop, "property")
            tag(cls, "class")
            add_edge(prop, cls, "rdfs:domain", {"axiom": name})
        elif name == "Range":
            prop, cls = str(get("property")), str(get("class_id"))
            tag(prop, "property")
            tag(cls, "class")
            add_edge(prop, cls, "rdfs:range", {"axiom": name})
        elif name == "InverseOf":
            left, right = str(get("left")), str(get("right"))
            tag(left, "property")
            tag(right, "property")
            add_edge(left, right, "owl:inverseOf", {"axiom": name, "symmetric": True})
        elif name in ("Symmetric", "Transitive"):
            prop = str(get("property"))
            tag(prop, "property")
            add_edge(prop, prop, f"owl:{name.lower()}Property", {"axiom": name})
        elif name == "Reflexive":
            prop, scope = str(get("property")), str(get("scope"))
            tag(prop, "property")
            tag(scope, "class")
            add_edge(prop, scope, "reflexiveIn", {"axiom": name})
        elif name == "PropertyChain":
            first, second, result = str(get("first")), str(get("second")), str(get("result"))
            tag(first, "property")
            tag(second, "property")
            tag(result, "property")
            axiom_id = str(getattr(axiom, "axiom_id", f"chain:{first}+{second}=>{result}"))
            reify(axiom_id, name, f"{first} ∘ {second} ⇒ {result}")
            add_edge(first, axiom_id, "chainFirst", {"axiom": name})
            add_edge(second, axiom_id, "chainSecond", {"axiom": name})
            add_edge(axiom_id, result, "chainResult", {"axiom": name})
        elif name == "PropertyChainN":
            steps = [str(item) for item in (get("steps") or ())]
            result = str(get("result"))
            for step in steps:
                tag(step, "property")
            tag(result, "property")
            axiom_id = str(getattr(axiom, "axiom_id", f"chainn:{'+'.join(steps)}=>{result}"))
            reify(axiom_id, name, f"{' ∘ '.join(steps)} ⇒ {result}")
            for index, step in enumerate(steps):
                add_edge(step, axiom_id, f"chainStep{index}", {"axiom": name})
            add_edge(axiom_id, result, "chainResult", {"axiom": name})
        elif name == "IntersectionSubClassOf":
            members = [str(item) for item in (get("members") or ())]
            sup = str(get("superclass"))
            for member in members:
                tag(member, "class")
            tag(sup, "class")
            axiom_id = str(getattr(axiom, "axiom_id", f"intersection:{'+'.join(sorted(members))}=>{sup}"))
            reify(axiom_id, name, f"{' ⊓ '.join(sorted(members))} ⇒ {sup}")
            for member in members:
                add_edge(member, axiom_id, "intersectionMember", {"axiom": name})
            add_edge(axiom_id, sup, "intersectionImplies", {"axiom": name})
        elif name == "UnionSubClassOf":
            members = [str(item) for item in (get("members") or ())]
            sup = str(get("superclass"))
            for member in members:
                tag(member, "class")
            tag(sup, "class")
            for member in members:
                add_edge(member, sup, "unionSubClassOf", {"axiom": name})
        elif name == "OnlyRestriction":
            sub, prop, filler = str(get("subclass")), str(get("property")), str(get("filler_class"))
            tag(sub, "class")
            tag(prop, "property")
            tag(filler, "class")
            axiom_id = str(getattr(axiom, "axiom_id", f"only:{sub}+{prop}=>{filler}"))
            reify(axiom_id, name, f"{sub} ⊑ {prop} only {filler}")
            add_edge(sub, axiom_id, "restrictionSubject", {"axiom": name})
            add_edge(prop, axiom_id, "restrictionProperty", {"axiom": name})
            add_edge(axiom_id, filler, "restrictionFiller", {"axiom": name})
        elif name == "ValueRestriction":
            sub, prop, value = str(get("subclass")), str(get("property")), str(get("value"))
            tag(sub, "class")
            tag(prop, "property")
            tag(value, "individual")
            axiom_id = str(getattr(axiom, "axiom_id", f"value:{sub}+{prop}={value}"))
            reify(axiom_id, name, f"{sub} ⊑ {prop} value {value}")
            add_edge(sub, axiom_id, "restrictionSubject", {"axiom": name})
            add_edge(prop, axiom_id, "restrictionProperty", {"axiom": name})
            add_edge(axiom_id, value, "restrictionValue", {"axiom": name})
        elif name == "SelfRestriction":
            scope, prop = str(get("scope")), str(get("property"))
            tag(scope, "class")
            tag(prop, "property")
            axiom_id = str(getattr(axiom, "axiom_id", f"self:{scope}+{prop}"))
            reify(axiom_id, name, f"{scope} ⊑ {prop} Self")
            add_edge(scope, axiom_id, "restrictionSubject", {"axiom": name})
            add_edge(prop, axiom_id, "restrictionSelfProperty", {"axiom": name})
            add_edge(axiom_id, scope, "restrictionSelf", {"axiom": name})
        elif name == "ClassifyFromValue":
            cls, prop, value = str(get("class_id")), str(get("property")), str(get("value"))
            tag(cls, "class")
            tag(prop, "property")
            tag(value, "individual")
            axiom_id = str(getattr(axiom, "axiom_id", f"classifyvalue:{cls}+{prop}={value}"))
            reify(axiom_id, name, f"{prop} value {value} ⇒ {cls}")
            add_edge(prop, axiom_id, "restrictionProperty", {"axiom": name})
            add_edge(value, axiom_id, "restrictionValue", {"axiom": name})
            add_edge(axiom_id, cls, "classifiesSubject", {"axiom": name})
        elif name == "ClassifyFromSelf":
            cls, prop = str(get("class_id")), str(get("property"))
            tag(cls, "class")
            tag(prop, "property")
            axiom_id = str(getattr(axiom, "axiom_id", f"classifyself:{cls}+{prop}"))
            reify(axiom_id, name, f"{prop}(x, x) ⇒ {cls}")
            add_edge(prop, axiom_id, "restrictionSelfProperty", {"axiom": name})
            add_edge(axiom_id, cls, "classifiesSubject", {"axiom": name})
        else:  # pragma: no cover - fail closed on unknown future axioms
            raise TypeError(f"unsupported ontology axiom: {name!r}")

    for term, kinds in roles.items():
        label = next(iter(kinds)) if len(kinds) == 1 else "term"
        node_values.setdefault(term, {
            "id": term, "labels": [label],
            "shape": "square",
            "properties": {"kind": label, "term": term, "label": term},
        })
        if len(kinds) > 1:
            node_values[term]["properties"]["roles"] = sorted(kinds)

    payload_meta = dict(meta or {})
    payload_meta["builder"] = "from_ontology"
    payload_meta["suggested_layout"] = "tree"
    payload_meta["ontology_id"] = str(getattr(ontology, "ontology_id", ""))
    revision = getattr(ontology, "revision_id", None)
    if revision is not None:
        payload_meta["revision_id"] = str(revision)
    payload_meta["axiom_count"] = len(axiom_list)
    return VizGraph.from_nodes_edges(
        list(node_values.values()),
        edge_values,
        max_nodes=max_nodes,
        max_edges=max_edges,
        absolute_max_nodes=absolute_max_nodes,
        absolute_max_edges=absolute_max_edges,
        meta=payload_meta,
    )
