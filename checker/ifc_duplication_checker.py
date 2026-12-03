"""
IFC Duplication Checker (IfcReduce) 1.0.0
==========================================
Detects and classifies duplicated information in IFC models, following the
IfcReduce duplication taxonomy (docs/taxonomy.xlsx): 35 checks,
39 finding codes, 9 levels in 5 tiers that follow the IFC schema.

  T0  L1  Exchange file           1.1 duplicate file (DATA section)
  T1  L2  Entity identity         2.1 duplicate GlobalId, 2.2 cross-file GlobalId
  T2  L3  Occurrences             3.1 identical, 3.2 overlapping, 3.3 redundant proxy,
                                  3.4 semantic duplicate, 3.5 cross-discipline overlap,
                                  3.6 superseded, 3.7 phase conflict*, 3.8 storey/building
      L4  Occurrence class        4.1 misclassified proxy*, 4.2 proxy ratio*
      L5  Type definitions        5.1 identical types, 5.2 near-duplicate types, 5.3 orphan*
  T3  L6  Property definitions    6.1-6.7 duplicated, contradictory, shared, synonym,
                                  redundant instance and type property sets
      L7  Relationships           7.1-7.6 containment, material, classification,
                                  group, aggregation, parallel decomposition
  T4  L8  Representation/placement 8.1 identical geometry, 8.2 representation,
                                  8.3 representation map, 8.4 placement (IFC4+)
      L9  Other resources         9.1 OwnerHistory, 9.2 material set
  (* related quality checks, not duplication)

Findings explained by another finding are reported as related (precedence
rules PR-01 to PR-11). Positions are compared in millimetres whatever the
model unit, from each element's geometry. The test bench (bench/) defines
the expected behaviour of every check.

Usage:
    python ifc_duplication_checker.py model.ifc -v
    python ifc_duplication_checker.py project_folder/ -r --csv results.csv
    python ifc_duplication_checker.py project_folder/ -x --csv results.csv --output report.txt
    python ifc_duplication_checker.py project_folder/ --describe-only --csv files.csv

Requirements:
    pip install -r requirements.txt   (IfcOpenShell, pinned)
"""

import argparse
import csv
import hashlib

# Raise CSV field size limit — findings can reference thousands of elements
csv.field_size_limit(10 * 1024 * 1024)  # 10 MB
import json
import logging
import math
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from itertools import combinations
from pathlib import Path
from typing import Any

import ifcopenshell
import ifcopenshell.geom
from ifcopenshell import open as ifc_open
from ifcopenshell.util.element import get_material, get_psets, get_type
from ifcopenshell.util.placement import get_local_placement

logger = logging.getLogger(__name__)

# Lazily initialised geom settings (shared across all calls)
_GEOM_SETTINGS = None


def _get_geom_settings():
    """Return a shared ifcopenshell.geom.settings instance."""
    global _GEOM_SETTINGS
    if _GEOM_SETTINGS is None:
        _GEOM_SETTINGS = ifcopenshell.geom.settings()
    return _GEOM_SETTINGS


def _compute_bbox_dims(element):
    """Compute axis-aligned bounding box dimensions for an element.

    Returns sorted (smallest, middle, largest) dimensions in model units,
    or None if geometry cannot be processed.  Sorting makes the result
    orientation-independent.
    """
    try:
        shape = ifcopenshell.geom.create_shape(_get_geom_settings(), element)
        verts = shape.geometry.verts
        if not verts or len(verts) < 9:  # need at least 3 vertices
            return None
        xs = verts[0::3]
        ys = verts[1::3]
        zs = verts[2::3]
        dx = max(xs) - min(xs)
        dy = max(ys) - min(ys)
        dz = max(zs) - min(zs)
        # Sort dimensions to make orientation-independent
        dims = sorted([round(dx, 1), round(dy, 1), round(dz, 1)])
        return tuple(dims)
    except Exception as exc:
        logger.debug("Suppressed exception: %s", exc)
        return None

# ─── Configuration ────────────────────────────────────────────────────────────

TOOL_VERSION = "1.0.0"   # bump on any change that can alter findings

# Seed for the sampled name-similarity statistics (3.2).  Classes with more
# than 50 type names are sampled; a fixed seed makes runs repeatable.
DEFAULT_SEED = 42
RANDOM_SEED = DEFAULT_SEED

PRODUCT_SUPERTYPES = ("IfcProduct",)
STRIP_KEYS = {"id", "GlobalId", "OwnerHistory"}
MAX_SERIALISE_DEPTH = 5

# Fallback thresholds — used only when adaptive computation fails or
# when there is insufficient data to derive thresholds statistically.
# These are deliberately conservative (wide) to avoid missing issues.
FALLBACK_OVERLAP_TOLERANCE_MM = 50.0
FALLBACK_NAME_THRESHOLD = 0.85
FALLBACK_TEMPORAL_GAP_DAYS = 30

# Adaptive threshold parameters
OVERLAP_TOLERANCE_FRACTION = 0.02   # fraction of element characteristic dimension
OVERLAP_MIN_MM = 1.0                # absolute minimum tolerance
OVERLAP_MAX_MM = 200.0              # absolute maximum tolerance
TEMPORAL_GAP_MULTIPLIER = 3.0       # flag if gap > N × median interval
PROXY_RATIO_WARNING = 0.25          # file-level proxy ratio for WARNING
PROXY_RATIO_INFO = 0.10             # file-level proxy ratio for INFO

# Revit system psets that are expected to be shared across many elements
REVIT_SYSTEM_PSETS = {
    "PSet_Revit_Phasing", "PSet_Revit_Type_Identity Data",
    "PSet_Revit_Type_Construction", "PSet_Revit_Type_Graphics",
    "PSet_Revit_Type_Other", "PSet_Revit_Type_Constraints",
    "PSet_Revit_Type_Dimensions", "PSet_Revit_Type_Materials and Finishes",
    "PSet_Revit_Type_Structural", "PSet_Revit_Type_IFC Parameters",
    "PSet_Revit_Constraints", "PSet_Revit_Structural",
    "PSet_Revit_Structural Analysis", "PSet_Revit_Analytical Model",
}

# Host-hosted IFC type pairs: (host_type, hosted_type)
# Elements in a hosting relationship at the same location are expected, not duplicates
HOST_HOSTED_PAIRS = {
    ("IfcWall", "IfcDoor"), ("IfcWall", "IfcWindow"),
    ("IfcWall", "IfcOpeningElement"), ("IfcWallStandardCase", "IfcDoor"),
    ("IfcWallStandardCase", "IfcWindow"), ("IfcWallStandardCase", "IfcOpeningElement"),
    ("IfcSlab", "IfcOpeningElement"), ("IfcSlab", "IfcStair"),
    ("IfcRoof", "IfcOpeningElement"), ("IfcCurtainWall", "IfcPlate"),
    ("IfcCurtainWall", "IfcMember"), ("IfcCurtainWall", "IfcDoor"),
    ("IfcCurtainWall", "IfcWindow"),
}

# Serialisation depth per check level (deeper for geometry, shallower for quick checks)
SERIALISE_DEPTH = {
    "element": 5,
    "type": 4,
    "geometry": 6,
    "pset": 3,
    "material": 4,
    "owner_history": 3,
}

# ─── Resolution strategies ───────────────────────────────────────────────────
# Each taxonomy code maps to a recommended resolution approach.
# Automation level: AUTO = tool can fix directly, SEMI = tool can suggest,
#                   MANUAL = requires human judgment

RESOLUTIONS = {
    "DUP_GUID": "AUTO: Regenerate GlobalId on duplicate entities, retaining the first occurrence.",
    "CROSS_FILE_GUID": "SEMI: Assign new GUIDs in the newer file; verify federation mappings are updated.",
    "DUP_ELEMENT": "SEMI: Delete redundant instances, keeping the one with richer property data. Verify spatial containment after removal.",
    "OVERLAP_ELEMENT": "MANUAL: Review co-located elements; if unintentional, delete the duplicate. Check QTO impact before removal.",
    "REDUNDANT_PROXY": "SEMI: The proxy matches a typed element in geometry and position; check that the typed element holds the proxy's properties, then delete the proxy.",
    "DUP_TYPE": "AUTO: Consolidate to a single type definition; re-point all IfcRelDefinesByType to the retained type.",
    "NEAR_DUP_TYPE": "SEMI: Review whether types should be merged. If properties match, consolidate; if intentionally different, differentiate names.",
    "ORPHAN_TYPE": "SEMI: Delete the unused type unless the file serves as a type library or template.",
    "DUP_PSET_ON_ELEMENT": "AUTO when one copy holds every property of the others with the same values (fix 6.1); SEMI otherwise.",
    "CONTRADICTORY_PROPS": "MANUAL: Resolve conflicting values by consulting the authoritative source (design intent, specifications).",
    "SHARED_PSET_STRUCTURAL": "AUTO: Merge the identical property sets into one set attached to every element (fix 6.3).",
    "SHARED_PSET_ACCIDENTAL": "AUTO: Merge the identical property sets into one set attached to every element (fix 6.3); whether the shared values are right is a separate review.",
    "SHARED_PSET": "AUTO: Merge the identical property sets into one set attached to every element (fix 6.3).",
    "DUP_QSET_ON_ELEMENT": "AUTO when the quantity sets are identical (fix 6.4); SEMI when values differ: decide which quantities are right.",
    "DUP_GEOMETRY": "AUTO: Replace duplicate representations with IfcMappedItem references to a shared RepresentationMap.",
    "DUP_REP_CONTEXT": "AUTO when the representations are identical (fix 8.2); SEMI when they differ: decide which representation to keep.",
    "DUP_MAPPED_ITEM": "AUTO: Merge identical IfcRepresentationMap entities into one and re-point their IfcMappedItems.",
    "DUP_SPATIAL_CONTAINMENT": "AUTO when the same structure is repeated (fix 7.1); MANUAL when the structures differ: decide the correct spatial assignment.",
    "DUP_MATERIAL_ASSOC": "SEMI: Review material assignments; remove redundant associations, resolve conflicts if materials differ.",
    "DUP_CLASSIFICATION": "AUTO: Keep one association of the repeated classification reference (fix 7.3).",
    "DUP_GROUP_ASSIGN": "AUTO: Remove duplicate group assignment relationships.",
    "DUP_STOREY": "MANUAL: Review whether storeys at same elevation are intentional (split levels) or duplicates.",
    "DUP_BUILDING": "MANUAL: Review whether multiple buildings with same name represent distinct structures.",
    "DUP_AGGREGATION": "AUTO: Remove duplicate aggregation relationships.",
    "PARALLEL_DECOMPOSITION": "SEMI: Review whether element should be aggregated or spatially contained, not both.",
    "DUP_PLACEMENT": "AUTO (IFC4 and later): Keep one of the placements that share parent and relative transform; re-point the other products' ObjectPlacement to it.",
    "DUP_FILE": "MANUAL: Determine which file is authoritative; archive or delete the duplicate.",
    "DUP_OWNER_HISTORY": "AUTO: Consolidate to a single IfcOwnerHistory instance; re-point all references.",
    "DUP_MATERIAL_SET": "AUTO: Consolidate to a single material set definition; re-point all IfcRelAssociatesMaterial.",
    "MISCLASS_PROXY": "SEMI: Reclassify IfcBuildingElementProxy to the suggested IFC type; migrate properties and geometry.",
    "HIGH_PROXY_RATIO": "MANUAL: Review IFC export settings; configure proper type mappings in authoring tool.",
    "CROSS_DISCIPLINE_OVERLAP": "MANUAL: Coordinate across disciplines; designate authoritative source per element and reconcile properties.",
    "SUPERSEDED_ELEMENT": "SEMI: Review whether the older element is still valid; delete if superseded by newer version.",
    "PHASE_CONFLICT": "MANUAL: Review phasing assignments; elements with demolished phase may need removal from active model.",
    "SHARED_TYPE_PSET": "AUTO (IFC4 and later): Keep one property set and list it in HasPropertySets of every type that carries a copy; remove the copies.",
    "REDUNDANT_INSTANCE_PSET": "AUTO: Remove instance-level property that duplicates its type-level value; the type pset is inherited automatically.",
    "SEMANTIC_DUP": "SEMI: Elements are functionally identical despite different representation methods. Consolidate to a single instance.",
}

# ─── Severity scoring framework ──────────────────────────────────────────────
# Each finding code is scored across 5 impact dimensions (0-3 scale):
#   0 = no impact, 1 = minor, 2 = moderate, 3 = severe
#
# Dimensions:
#   schema   — Does this violate the IFC specification or standard?
#   software — Will downstream BIM tools crash, error, or misbehave?
#   qto      — Does this affect quantity take-offs or cost estimation?
#   interop  — Does this impair data exchange between disciplines/tools?
#   bloat    — Does this inflate file size without functional benefit?
#
# Severity thresholds (applied to max score across dimensions):
#   CRITICAL  = max_score >= 3 (any dimension at severe)
#   WARNING   = max_score >= 2 (any dimension at moderate)
#   INFO      = max_score >= 1 (any dimension at minor)
#   INFO-LOW  = max_score == 0 (no meaningful impact)

SEVERITY_SCORES = {
    # code:                  (schema, software, qto, interop, bloat)
    "DUP_GUID":              (3, 3, 0, 3, 0),  # violates spec, crashes tools, breaks exchange
    "CROSS_FILE_GUID":       (3, 2, 0, 3, 0),  # spec violation in federated context
    "DUP_ELEMENT":           (0, 1, 3, 2, 2),  # double-counting is the primary risk
    "OVERLAP_ELEMENT":       (0, 1, 2, 2, 2),  # co-located non-identical elements: WARNING, not CRITICAL
                                               #   (exact duplicates are caught by 3.1 DUP_ELEMENT)
    "REDUNDANT_PROXY":       (0, 1, 1, 2, 1),  # confuses tools, minor QTO risk
    "SEMANTIC_DUP":          (0, 1, 3, 2, 2),  # functionally identical but syntactically different
    "DUP_TYPE":              (0, 1, 0, 2, 2),  # bloats type lists, confuses schedules
    "NEAR_DUP_TYPE":         (0, 0, 0, 1, 1),  # minor confusion risk
    "ORPHAN_TYPE":           (0, 0, 0, 0, 1),  # pure bloat
    "DUP_PSET_ON_ELEMENT":   (1, 2, 1, 2, 1),  # ambiguous data, tools may pick wrong pset
    "CONTRADICTORY_PROPS":   (1, 2, 2, 3, 0),  # conflicting data impairs all downstream use
    "SHARED_PSET":           (0, 0, 0, 0, 0),  # expected behaviour — Revit system / structural
    "SHARED_PSET_STRUCTURAL":(0, 0, 0, 0, 1),  # minor optimisation opportunity
    "SHARED_PSET_ACCIDENTAL":(0, 0, 0, 1, 1),  # may indicate copy-paste error
    "DUP_QSET_ON_ELEMENT":   (1, 2, 2, 2, 1),  # ambiguous quantities
    "SYNONYM_PROPS":         (0, 0, 0, 1, 0),  # redundant but harmless
    "SYNONYM_CONFLICT":      (0, 1, 1, 2, 0),  # conflicting values under synonym names
    "DUP_GEOMETRY":          (0, 0, 0, 0, 2),  # pure bloat — missed mapped rep optimisation
    "DUP_REP_CONTEXT":       (1, 2, 0, 1, 1),  # viewers may render incorrectly
    "DUP_MAPPED_ITEM":       (0, 0, 0, 0, 1),  # minor bloat
    "DUP_SPATIAL_CONTAINMENT":(1, 2, 1, 2, 0),  # element appears in multiple spaces
    "DUP_MATERIAL_ASSOC":    (1, 2, 1, 2, 0),  # ambiguous material for scheduling/QTO
    "DUP_CLASSIFICATION":    (0, 1, 0, 2, 0),  # confuses classification-based queries
    "DUP_GROUP_ASSIGN":      (0, 1, 0, 1, 0),  # minor — affects group-based filtering
    "DUP_STOREY":            (0, 2, 0, 2, 0),  # confuses spatial navigation
    "DUP_BUILDING":          (0, 2, 0, 2, 0),  # confuses project structure
    "DUP_AGGREGATION":       (1, 1, 0, 2, 0),  # breaks decomposition tree
    "PARALLEL_DECOMPOSITION":(1, 1, 0, 1, 0),  # unusual but not always wrong
    "DUP_PLACEMENT":         (0, 0, 0, 0, 2),  # pure bloat — identical transforms as separate entities
    "DUP_FILE":              (0, 1, 2, 2, 2),  # both copies federated -> double QTO, unclear authority
    "DUP_OWNER_HISTORY":     (0, 0, 0, 0, 2),  # pure bloat
    "DUP_MATERIAL_SET":      (0, 0, 0, 0, 1),  # minor bloat
    "MISCLASS_PROXY":        (0, 1, 1, 2, 0),  # impairs filtering, scheduling, QTO
    "HIGH_PROXY_RATIO":      (0, 1, 1, 2, 0),  # systemic classification failure
    "CROSS_DISCIPLINE_OVERLAP":(0, 1, 2, 3, 0),  # property conflicts across disciplines
    "SUPERSEDED_ELEMENT":    (0, 1, 3, 2, 1),  # old + new double-count like 3.1/3.4; stale values
    "PHASE_CONFLICT":        (0, 0, 1, 1, 1),  # demolished elements in active export
    "SHARED_TYPE_PSET":       (0, 0, 0, 0, 1),  # identical set copied on several types — bloat (IFC4+)
    "REDUNDANT_INSTANCE_PSET":(0, 0, 0, 0, 1),  # instance pset duplicates type pset — pure bloat
}

IMPACT_DIMENSION_NAMES = ["schema", "software", "qto", "interop", "bloat"]

# Dimension weights for priority scoring within severity bands.
# Higher weight = more critical impact dimension.
DIMENSION_WEIGHTS = {
    "schema": 3,    # spec violations are most fundamental
    "software": 2,  # tool failures block workflows
    "qto": 2,       # cost errors have financial consequences
    "interop": 2,   # exchange failures break collaboration
    "bloat": 1,     # efficiency concern, not correctness
}

# Dimension priority order for tie-breaking when selecting dominant dimension
DIMENSION_PRIORITY = ["schema", "software", "qto", "interop", "bloat"]

# Short labels for severity display
DIMENSION_SHORT = {
    "schema": "SCHEMA", "software": "SOFTWARE", "qto": "QTO",
    "interop": "INTEROP", "bloat": "BLOAT",
}


def compute_severity(code, context=None):
    """Compute composite severity from the scoring matrix.

    Returns a composite severity label like "CRITICAL-SCHEMA" or "WARNING-QTO"
    that encodes both the severity band and the dominant impact dimension.

    Args:
        code: Finding code (e.g. "DUP_GUID")
        context: Optional dict with contextual factors that can modify scores:
            - "has_qto_impact": bool — elevates QTO score if quantities detected
            - "has_property_conflicts": bool — elevates interop score
            - "element_count": int — high counts may elevate bloat score

    Returns:
        (composite_severity, scores_dict, priority_score)
        where:
            composite_severity: "CRITICAL-SCHEMA", "WARNING-QTO", etc.
            scores_dict: {schema: N, software: N, qto: N, interop: N, bloat: N}
            priority_score: weighted sum for ranking within severity bands
    """
    base_scores = SEVERITY_SCORES.get(code)
    if base_scores is None:
        return "INFO-INTEROP", {}, 1

    scores = dict(zip(IMPACT_DIMENSION_NAMES, base_scores))

    # Contextual adjustments
    if context:
        if context.get("has_qto_impact") and scores.get("qto", 0) < 2:
            scores["qto"] = max(scores["qto"], 2)
        if context.get("has_property_conflicts") and scores.get("interop", 0) < 2:
            scores["interop"] = max(scores["interop"], 2)
        if context.get("element_count", 0) > 100 and scores.get("bloat", 0) < 2:
            scores["bloat"] = max(scores["bloat"], 2)

    max_score = max(scores.values())

    # Determine severity band
    if max_score >= 3:
        band = "CRITICAL"
    elif max_score >= 2:
        band = "WARNING"
    elif max_score >= 1:
        band = "INFO"
    else:
        band = "INFO-LOW"

    # Determine dominant dimension (highest score, ties broken by priority)
    dominant = None
    if max_score > 0:
        for dim in DIMENSION_PRIORITY:
            if scores.get(dim, 0) == max_score:
                dominant = dim
                break
    if dominant is None:
        dominant = "bloat"  # default for zero-impact findings

    # Compute weighted priority score for ranking within bands
    priority_score = sum(scores.get(d, 0) * DIMENSION_WEIGHTS[d]
                         for d in IMPACT_DIMENSION_NAMES)

    composite = f"{band}-{DIMENSION_SHORT[dominant]}"
    return composite, scores, priority_score


def severity_band(composite_severity):
    """Extract the severity band from a composite severity label.
    e.g. 'CRITICAL-SCHEMA' -> 'CRITICAL', 'INFO-LOW-BLOAT' -> 'INFO-LOW'"""
    if composite_severity.startswith("INFO-LOW"):
        return "INFO-LOW"
    return composite_severity.split("-")[0] if "-" in composite_severity else composite_severity


def severity_dimension(composite_severity):
    """Extract the dominant dimension from a composite severity label.
    e.g. 'CRITICAL-SCHEMA' -> 'SCHEMA', 'INFO-LOW-BLOAT' -> 'BLOAT'"""
    if composite_severity.startswith("INFO-LOW-"):
        return composite_severity[9:]  # after "INFO-LOW-"
    parts = composite_severity.split("-")
    return parts[1] if len(parts) > 1 else ""


def compose_severity(band, code, context=None):
    """Build a composite severity label using a manually-determined band
    but the dominant dimension from the scoring matrix.

    Use this for 'nuanced' findings where the check logic determines the
    severity band (e.g. WARNING vs INFO) but the dimension tag should
    still come from the impact scores.

    Args:
        band: Severity band ("CRITICAL", "WARNING", "INFO", "INFO-LOW").
        code: Finding code used to look up impact scores.
        context: Optional context dict (same as compute_severity).

    Returns:
        (composite_severity, scores_dict, priority_score)
    """
    computed, scores, priority = compute_severity(code, context)
    dim = severity_dimension(computed)
    if dim:
        return f"{band}-{dim}", scores, priority
    return f"{band}-BLOAT", scores, priority


# ─── Data structures ─────────────────────────────────────────────────────────

@dataclass
class Finding:
    """A single duplication finding."""
    level: str          # e.g. "1.1", "2.2"
    code: str           # short machine-readable code
    severity: str       # CRITICAL / WARNING / INFO / INFO-LOW
    message: str
    elements: list = field(default_factory=list)  # [(#id, guid, name, type), ...]
    detail: dict = field(default_factory=dict)
    resolution: str = ""  # recommended fix strategy
    impact_scores: dict = field(default_factory=dict)  # {schema, software, qto, interop, bloat}
    # Precedence: a related finding is explained by a primary finding
    finding_id: str = ""
    role: str = "primary"            # primary | related
    related_to: str = ""             # finding_id of the primary it is related to
    rule: str = ""                   # precedence rule that linked it (PR-xx)
    related: list = field(default_factory=list)   # finding_ids related to this primary
    highest_related_severity: str = ""

@dataclass
class FileReport:
    filepath: str
    total_entities: int = 0
    total_products: int = 0
    findings: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    file_hash: str = ""
    adaptive_thresholds: dict = field(default_factory=dict)  # computed thresholds for this file
    placement_failures: int = 0  # products where origin extraction failed
    ifc_model: Any = None  # cached ifcopenshell model (set by analyse_file)
    # Run metadata (schema, authoring tool, size and runtime of each file)
    schema: str = ""             # e.g. IFC2X3, IFC4
    authoring_tool: str = ""     # from the STEP header (originating system)
    file_size_mb: float | None = None
    elapsed_s: float | None = None
    status: str = ""             # analysed | described | skipped | failed


@dataclass
class CheckContext:
    """Shared state passed to individual check functions.

    Populated by analyse_file before checks run.  Check functions may
    read any field and append to ``prior_findings`` so that downstream
    checks can skip already-reported elements.
    """
    ifc: Any = None                     # the open ifcopenshell model
    all_entities: list = field(default_factory=list)
    products: list = field(default_factory=list)
    report: FileReport = field(default_factory=FileReport)

    # Precomputed data
    overlap_tolerances: dict = field(default_factory=dict)
    overlap_global: float = 50.0
    qto: bool = False                    # whether to compute QTO impact estimates
    hosting_map: dict = field(default_factory=dict)
    el_pset_map: dict = field(default_factory=dict)   # element_id -> list of pset dicts
    el_type_map: dict = field(default_factory=dict)    # element_id -> type_id
    el_type_entity: dict = field(default_factory=dict)  # element_id -> type entity object
    type_instance_count: dict = field(default_factory=dict)  # type_id -> instance count
    type_products: list = field(default_factory=list)
    placement_failures: list = field(default_factory=list)

    # Caches — populated lazily, shared across checks
    _psets_cache: dict = field(default_factory=dict)        # element_id -> psets dict
    _fingerprint_cache: dict = field(default_factory=dict)  # element_id -> (hash, payload)
    _rep_fp_cache: dict = field(default_factory=dict)       # element_id -> rep_hash or None
    _rep_fp_computed: set = field(default_factory=set)       # track which ids have been computed
    _origin_cache: dict = field(default_factory=dict)       # element_id -> (x,y,z) or None
    _origin_computed: set = field(default_factory=set)       # track which ids have been computed
    mm_per_unit: float = 1.0          # model length unit in millimetres
    connected_ports: set = field(default_factory=set)  # frozensets of connected port ids

    # Cross-check coordination
    prior_findings: list = field(default_factory=list)  # all findings so far

    def get_psets(self, element):
        """Cached wrapper around _get_psets_safe."""
        eid = element.id()
        if eid not in self._psets_cache:
            self._psets_cache[eid] = _get_psets_safe(element)
        return self._psets_cache[eid]

    def get_fingerprint(self, element):
        """Cached wrapper around fingerprint_element."""
        eid = element.id()
        if eid not in self._fingerprint_cache:
            # Compute rep hash first (cheap if already cached) so
            # fingerprint_element can skip deep-serialising Representation.
            rep_hash = self.get_rep_fingerprint(element)
            self._fingerprint_cache[eid] = fingerprint_element(element, rep_hash=rep_hash)
        return self._fingerprint_cache[eid]

    def get_rep_fingerprint(self, element):
        """Cached wrapper around fingerprint_representation."""
        eid = element.id()
        if eid not in self._rep_fp_computed:
            self._rep_fp_computed.add(eid)
            if not hasattr(self, "_content_memo"):
                self._content_memo = {}
            self._rep_fp_cache[eid] = fingerprint_representation(element, self._content_memo)
        return self._rep_fp_cache.get(eid)

    def get_position(self, element):
        """Position used for co-location (3.2, 3.3, 3.4, 3.6), in millimetres.

        decision D-10: the position of the element's geometry (its
        placement applied to the centre of its Body bounding box), so the
        result does not depend on how placements are stored (one shared
        placement, separate placements, placement at the origin with the
        geometry carrying the position). Elements without processable
        geometry use their placement origin."""
        centre = self.geometry_centre(element)
        return centre if centre is not None else self.get_origin(element)

    def geometry_box(self, element):
        cache = self.__dict__.setdefault("_geom_box", {})
        eid = element.id()
        if eid not in cache:
            cache[eid] = _geometry_box_mm(element)
        return cache[eid]

    def geometry_centre(self, element):
        box = self.geometry_box(element)
        return box[0] if box is not None else None

    def geom_close(self, a, b, tol_mm):
        """Co-located means the geometry's bounding boxes have their
        centres within tol_mm (D-10) and similar sizes: each dimension within
        tol_mm or 10% of the larger one (D-11), so nested or concentric parts
        of different sizes are not taken for duplicates. Elements without
        processable geometry cannot be refuted: True."""
        ba, bb = self.geometry_box(a), self.geometry_box(b)
        if ba is None or bb is None:
            return True
        if math.dist(ba[0], bb[0]) > tol_mm:
            return False
        return all(abs(x - y) <= max(tol_mm, 0.10 * max(x, y)) for x, y in zip(ba[1], bb[1]))

    def get_origin(self, element):
        """Cached wrapper around _get_placement_origin."""
        eid = element.id()
        if eid not in self._origin_computed:
            self._origin_computed.add(eid)
            o = _get_placement_origin(element, self.placement_failures)
            # origins are returned in millimetres, whatever the model unit,
            # so every distance and tolerance in the checks is in millimetres
            self._origin_cache[eid] = (tuple(c * self.mm_per_unit for c in o) if o is not None else None)
        return self._origin_cache.get(eid)


# ─── Check registry ──────────────────────────────────────────────────────────
# Each check function is decorated with @register_check(level, name) and
# receives a CheckContext, returning list[Finding].  analyse_file runs them
# in registration order.

_CHECK_REGISTRY: list[tuple[str, str, callable]] = []


def register_check(level: str, name: str):
    """Decorator that registers a per-file check function."""
    def decorator(fn):
        _CHECK_REGISTRY.append((level, name, fn))
        return fn
    return decorator

def _serialise_value(val, depth, max_depth, visited):
    if val is None:
        return None
    if isinstance(val, (int, float, bool, str)):
        return val
    if hasattr(val, "get_info"):
        return _serialise_entity(val, depth + 1, max_depth, visited)
    if isinstance(val, (tuple, list)):
        return [_serialise_value(v, depth, max_depth, visited) for v in val]
    return str(val)


def _serialise_entity(entity, depth=0, max_depth=MAX_SERIALISE_DEPTH, visited=None):
    if entity is None or depth > max_depth:
        return None
    if visited is None:
        visited = set()
    eid = entity.id()
    if eid in visited:
        return f"<ref:{entity.is_a()}#{eid}>"
    visited.add(eid)
    info = entity.get_info()
    result = {"_type": info.get("type", entity.is_a())}
    for key, val in info.items():
        if key in STRIP_KEYS or key == "type":
            continue
        result[key] = _serialise_value(val, depth, max_depth, visited)
    return result


def _hash_dict(d) -> str:
    raw = json.dumps(d, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _clean_psets(psets):
    return {name: {k: v for k, v in props.items() if k != "id"} for name, props in psets.items()}


def _get_psets_safe(element):
    try:
        return _clean_psets(get_psets(element))
    except Exception as exc:
        logger.debug("Suppressed exception: %s", exc)
        return {}


def _el_tuple(el):
    """Return a standard (id, guid, name, type) tuple for an element."""
    return (el.id(), getattr(el, "GlobalId", "?"), getattr(el, "Name", None), el.is_a())


def _classification_system(ref):
    """Name of the classification system a reference belongs to, following
    ReferencedSource up to an IfcClassification (IFC2X3 and IFC4)."""
    seen = 0
    src = getattr(ref, "ReferencedSource", None)
    while src is not None and seen < 20:
        if src.is_a("IfcClassification"):
            return (getattr(src, "Name", None) or "?", getattr(src, "Edition", None) or "")
        src = getattr(src, "ReferencedSource", None)
        seen += 1
    return None


def _rel_children(rel):
    """RelatedObjects of a relationship, guarded against None/malformed data.

    Some exporters emit IfcRel* entities with an unset RelatedObjects
    aggregate (None instead of an empty list), which makes a bare
    ``for x in rel.RelatedObjects`` raise TypeError.  Always iterate via
    this helper.
    """
    return getattr(rel, "RelatedObjects", None) or ()


class _UnionFind:
    """Minimal union-find for collapsing pairwise matches into groups.

    Used so that a cluster of N mutually-matching elements is reported as
    a single finding (one equivalence class) rather than C(N,2) pairs.
    """

    def __init__(self):
        self.parent = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        # path compression
        while self.parent[x] != root:
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb

    def groups(self):
        out = defaultdict(list)
        for x in self.parent:
            out[self.find(x)].append(x)
        return list(out.values())


# Spatial structure: not physical elements, shared by every file of a federation
OVERLAP_SKIP_SPATIAL = {
    "IfcBuildingStorey", "IfcBuilding", "IfcSite", "IfcSpace", "IfcProject",
}


def _origin_is_zero(origin, eps=1e-6):
    """True if a placement origin is the model default (0,0,0).

    Many authoring tools park distinct elements on a shared placement at
    the origin; co-location there is almost always a modelling default
    rather than a genuine geometric clash, so it should not be flagged as
    an overlap on its own.
    """
    return origin is not None and all(abs(c) < eps for c in origin)


# ─── Fingerprinting ──────────────────────────────────────────────────────────

# Module-level caches for shared entity serialisations.
# Type and material objects are referenced by many products, so serialising
# them once and reusing the result across all instances avoids the dominant
# cost in fingerprint_element (deep recursive walk × N instances).
_TYPE_SERIAL_CACHE: dict = {}    # type_entity_id -> serialised dict
_MATERIAL_SERIAL_CACHE: dict = {}  # material_entity_id -> serialised dict


def _serialise_type_cached(type_entity):
    """Hash of a type entity's serialisation, cached per file.

    returns the hash, not the serialised dict.  Element fingerprints
    embed it, so equal types still give equal fingerprints, but a type with
    large representation maps is no longer re-encoded for every instance
    (that made fingerprinting quadratic: minutes on a 47 MB model)."""
    tid = type_entity.id()
    if tid not in _TYPE_SERIAL_CACHE:
        _TYPE_SERIAL_CACHE[tid] = _hash_dict(_serialise_entity(type_entity))
    return _TYPE_SERIAL_CACHE[tid]


def _serialise_material_cached(material_entity):
    """Hash of a material entity's serialisation, cached per file (as above)."""
    mid = material_entity.id()
    if mid not in _MATERIAL_SERIAL_CACHE:
        _MATERIAL_SERIAL_CACHE[mid] = _hash_dict(_serialise_entity(material_entity))
    return _MATERIAL_SERIAL_CACHE[mid]


def fingerprint_element(element, rep_hash=None):
    """Fingerprint an element by serialising its attributes, psets, type, and material.

    Args:
        element: An IfcProduct instance.
        rep_hash: Optional pre-computed representation fingerprint hash.
            If provided, substituted for the expensive deep serialisation
            of the Representation attribute.
    """
    payload = {}
    info = element.get_info()
    payload["_type"] = info.get("type", element.is_a())
    for key, val in info.items():
        if key in STRIP_KEYS or key == "type":
            continue
        if key == "Representation":
            # Use pre-computed hash if available, otherwise compute it.
            if rep_hash is not None:
                payload[key] = rep_hash
            elif val is not None:
                s = _serialise_entity(val)
                payload[key] = _hash_dict(s) if s else None
            else:
                payload[key] = None
            continue
        if hasattr(val, "get_info"):
            payload[key] = _serialise_entity(val)
        elif isinstance(val, (tuple, list)):
            payload[key] = [_serialise_value(v, 0, MAX_SERIALISE_DEPTH, set()) for v in val]
        else:
            payload[key] = val
    payload["_psets"] = _get_psets_safe(element)
    try:
        t = get_type(element)
        if t:
            payload["_type_ref"] = _serialise_type_cached(t)
    except Exception as exc:
        logger.debug("Suppressed exception: %s", exc)
        pass
    try:
        m = get_material(element)
        if m:
            payload["_material"] = _serialise_material_cached(m)
    except Exception as exc:
        logger.debug("Suppressed exception: %s", exc)
        pass
    return _hash_dict(payload), payload


def fingerprint_type_object(te):
    payload = {}
    info = te.get_info()
    payload["_type"] = info.get("type", te.is_a())
    for key, val in info.items():
        if key in STRIP_KEYS or key == "type":
            continue
        if hasattr(val, "get_info"):
            payload[key] = _serialise_entity(val)
        elif isinstance(val, (tuple, list)):
            payload[key] = [_serialise_value(v, 0, MAX_SERIALISE_DEPTH, set()) for v in val]
        else:
            payload[key] = val
    try:
        payload["_psets"] = _clean_psets(get_psets(te))
    except Exception as exc:
        logger.debug("Suppressed exception: %s", exc)
        pass
    return _hash_dict(payload), payload


def _content_hash(entity, memo):
    """Hash an entity graph by content, at full depth and without STEP ids.

    Each entity's hash covers its type and attribute values, with every
    referenced entity replaced by that entity's own content hash (a Merkle
    hash). Two subgraphs hash equal exactly when they have the same content,
    however their ids are numbered or shared.  `memo` (id -> hash) makes the
    cost linear in the number of entities visited.  (replaces the
    depth-5 serialisation, which ignored surface-model and B-rep vertices.)"""
    eid = entity.id()
    if eid and eid in memo:
        return memo[eid]
    info = entity.get_info(include_identifier=False, recursive=False)
    parts = [info.pop("type", entity.is_a())]
    for key in sorted(info):
        if key in STRIP_KEYS:
            continue
        parts.append(f"{key}={_content_value(info[key], memo)}")
    h = hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:16]
    if eid:
        memo[eid] = h
    return h


def _content_value(v, memo):
    if isinstance(v, ifcopenshell.entity_instance):
        if v.id():
            return _content_hash(v, memo)
        return f"{v.is_a()}({v.wrappedValue!r})"   # typed simple value, e.g. IfcLabel
    if isinstance(v, (list, tuple)):
        return "[" + ",".join(_content_value(x, memo) for x in v) + "]"
    return repr(v)


def _is_mapped_reuse(element):
    """True when every representation item of the element is an IfcMappedItem,
    i.e. its geometry is already shared through an IfcRepresentationMap."""
    rep = getattr(element, "Representation", None)
    items = [i for r in (getattr(rep, "Representations", None) or []) for i in (r.Items or [])]
    return bool(items) and all(i.is_a("IfcMappedItem") for i in items)


def fingerprint_representation(element, memo=None):
    rep = getattr(element, "Representation", None)
    if rep is None:
        return None
    return _content_hash(rep, {} if memo is None else memo)


# ─── Semantic equivalence layer ──────────────────────────────────────────────
# Addresses the limitation that syntactic fingerprinting misses semantically
# equivalent elements expressed differently (different geometry methods,
# different units, different property naming conventions).

# Common property name synonyms for normalisation
_PROPERTY_SYNONYMS = {
    # Fire rating
    "firerating": "FireRating", "fire_rating": "FireRating",
    "fire rating": "FireRating", "feuerwiderstandsklasse": "FireRating",
    "feuerbeständigkeit": "FireRating",
    # Load bearing
    "loadbearing": "LoadBearing", "load_bearing": "LoadBearing",
    "load bearing": "LoadBearing", "tragend": "LoadBearing",
    # Thermal transmittance
    "thermaltransmittance": "ThermalTransmittance",
    "thermal_transmittance": "ThermalTransmittance",
    "u-value": "ThermalTransmittance", "u_value": "ThermalTransmittance",
    "uvalue": "ThermalTransmittance", "u-wert": "ThermalTransmittance",
    # External
    "isexternal": "IsExternal", "is_external": "IsExternal",
    "external": "IsExternal", "außen": "IsExternal",
    # Reference
    "reference": "Reference", "referenz": "Reference", "ref": "Reference",
    # Status
    "status": "Status", "zustand": "Status",
    # Acoustic rating
    "acousticrating": "AcousticRating", "acoustic_rating": "AcousticRating",
    "schalldämmung": "AcousticRating",
}

# Length unit conversion factors to mm
_LENGTH_UNITS = {
    "mm": 1.0, "millimeter": 1.0, "millimetre": 1.0,
    "cm": 10.0, "centimeter": 10.0, "centimetre": 10.0,
    "m": 1000.0, "meter": 1000.0, "metre": 1000.0,
    "in": 25.4, "inch": 25.4, "inches": 25.4,
    "ft": 304.8, "foot": 304.8, "feet": 304.8,
}

# Pre-sorted by suffix length descending so longer suffixes match first
# (e.g. "cm" before "m", "inches" before "in")
_LENGTH_UNITS_SORTED = sorted(_LENGTH_UNITS.items(), key=lambda x: -len(x[0]))


def _normalise_property_name(name):
    """Normalise a property name to a canonical form using synonym mapping."""
    key = name.lower().strip().replace(" ", "").replace("_", "").replace("-", "")
    return _PROPERTY_SYNONYMS.get(key, name)


def _normalise_property_value(value, name_hint=""):
    """Attempt to normalise a property value to a canonical representation.
    Handles unit conversion for common length/area/volume values."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return round(float(value), 4)
    if isinstance(value, str):
        # Try to parse "2.5 m" or "2500 mm" style values
        val_str = value.strip().lower()
        for unit, factor in _LENGTH_UNITS_SORTED:
            if val_str.endswith(unit):
                try:
                    num = float(val_str[:-(len(unit))].strip())
                    return round(num * factor, 4)  # normalise to mm
                except ValueError:
                    pass
        # Boolean string normalisation
        if val_str in ("true", "yes", "ja", "1"):
            return True
        if val_str in ("false", "no", "nein", "0"):
            return False
        return value
    return value


def _semantic_clusters(ctx, group, max_pairwise=400):
    """Split a co-located group into clusters of genuine semantic duplicates
   : apply the same pair filters as 3.2 (aggregation parents, hosting,
    siblings under one parent) and D-06 (connected
    ports).  Returns the clusters with two or more elements."""
    if len(group) < 2:
        return []
    if len(group) > max_pairwise:
        return [group]
    group = _collapse_connected_ports(group, ctx.connected_ports)   # D-06
    if len(group) < 2:
        return []
    hosting_map = ctx.hosting_map or {}
    parents = ctx.__dict__.get("_aggregation_parents")
    if parents is None:   # as in 3.2: elements that aggregate parts occupy their parts' place
        parents = set()
        for rel in ctx.ifc.by_type("IfcRelAggregates"):
            ro = getattr(rel, "RelatingObject", None)
            if ro is not None and ro.is_a("IfcElement"):
                parents.add(ro.id())
        ctx.__dict__["_aggregation_parents"] = parents
    els = [e for e in group if e.id() not in parents]
    uf = _UnionFind()
    by_id = {e.id(): e for e in els}
    for i, a in enumerate(els):
        for b in els[i + 1:]:
            ia, ib = a.id(), b.id()
            if _both_connected_ports(ctx, ia, ib):
                continue
            if hosting_map.get(ia) == ib or hosting_map.get(ib) == ia:
                continue
            pa, pb = hosting_map.get(ia), hosting_map.get(ib)
            if pa is not None and pa == pb:
                continue
            tol_ab = ctx.overlap_tolerances.get(a.is_a(), ctx.overlap_global)
            if not ctx.geom_close(a, b, max(tol_ab, 1.0)):
                continue   # D-10
            uf.union(ia, ib)
    return [[by_id[i] for i in sorted(g)] for g in uf.groups() if len(g) > 1]


def _semantic_fp_cached(ctx, el):
    cache = ctx.__dict__.setdefault("_sem_fp_cache", {})
    eid = el.id()
    if eid not in cache:
        try:
            cache[eid] = semantic_fingerprint_element(el, psets=ctx.get_psets(el))[0]
        except Exception as exc:
            logger.debug("Suppressed exception: %s", exc)
            cache[eid] = None
    return cache[eid]


def semantic_fingerprint_element(element, psets=None):
    """Create a semantic fingerprint that is resilient to syntactic variation.

    Unlike fingerprint_element() which hashes the raw serialised entity,
    this produces a normalised representation based on:
    - IFC type
    - Normalised property names and values
    - Derived quantities (from BaseQuantities, independent of geometry method)
    - Material identity
    - Type assignment identity

    Two elements with the same semantic fingerprint are functionally equivalent
    even if their geometry representation method differs.

    Args:
        element: An IfcProduct instance.
        psets: Optional pre-fetched psets dict (avoids redundant get_psets call).
    """
    payload = {"_type": element.is_a()}

    # Normalised properties
    try:
        if psets is None:
            psets = get_psets(element)
        normalised_psets = {}
        for pset_name, props in psets.items():
            norm_props = {}
            for k, v in props.items():
                if k == "id":
                    continue
                norm_key = _normalise_property_name(k)
                norm_val = _normalise_property_value(v, norm_key)
                norm_props[norm_key] = norm_val
            if norm_props:
                normalised_psets[pset_name] = norm_props
        payload["_psets"] = normalised_psets
    except Exception:
        payload["_psets"] = {}

    # Derived quantities (representation-independent)
    quantities = _extract_quantities(element, psets=psets)
    if quantities:
        # Round quantities to reduce floating-point noise
        payload["_quantities"] = {k: round(v, 2) if isinstance(v, float) else v
                                   for k, v in sorted(quantities.items())}
    # Note: bbox fallback via create_shape() removed — too expensive for
    # semantic fingerprinting.  Elements without BaseQuantities are compared
    # by type, properties, material, and type assignment only.

    # Type assignment (by name + type class, not by entity reference)
    try:
        t = get_type(element)
        if t:
            payload["_type_name"] = getattr(t, "Name", None)
            payload["_type_class"] = t.is_a()
    except Exception as exc:
        logger.debug("Suppressed exception: %s", exc)
        pass

    # Material (by name, not entity reference)
    try:
        m = get_material(element)
        if m:
            payload["_material_name"] = getattr(m, "Name", None) or m.is_a()
    except Exception as exc:
        logger.debug("Suppressed exception: %s", exc)
        pass

    return _hash_dict(payload), payload


def _compare_semantic_fingerprints(payload_a, payload_b):
    """Compare two semantic fingerprint payloads and return a similarity
    score (0.0 to 1.0) and a dict of differences.

    This enables detection of near-semantic-duplicates — elements that are
    almost equivalent but differ in a few properties.
    """
    all_keys = set(payload_a.keys()) | set(payload_b.keys())
    if not all_keys:
        return 1.0, {}

    matching = 0
    total = 0
    differences = {}

    for key in all_keys:
        val_a = payload_a.get(key)
        val_b = payload_b.get(key)

        if key == "_psets":
            # Compare psets at property level
            psets_a = val_a or {}
            psets_b = val_b or {}
            all_pset_names = set(psets_a.keys()) | set(psets_b.keys())
            for pname in all_pset_names:
                pa = psets_a.get(pname, {})
                pb = psets_b.get(pname, {})
                all_props = set(pa.keys()) | set(pb.keys())
                for prop in all_props:
                    total += 1
                    va = pa.get(prop)
                    vb = pb.get(prop)
                    if va == vb:
                        matching += 1
                    else:
                        differences[f"{pname}.{prop}"] = (str(va)[:30], str(vb)[:30])
        elif key == "_quantities":
            # Compare quantities with tolerance
            qa = val_a or {}
            qb = val_b or {}
            all_qkeys = set(qa.keys()) | set(qb.keys())
            for qk in all_qkeys:
                total += 1
                qva = qa.get(qk)
                qvb = qb.get(qk)
                if qva == qvb:
                    matching += 1
                elif isinstance(qva, (int, float)) and isinstance(qvb, (int, float)):
                    # Allow 1% tolerance for floating-point differences
                    denom = max(abs(qva), abs(qvb), 1e-9)
                    if abs(qva - qvb) / denom < 0.01:
                        matching += 1
                    else:
                        differences[f"qty.{qk}"] = (qva, qvb)
                else:
                    differences[f"qty.{qk}"] = (str(qva)[:30], str(qvb)[:30])
        else:
            total += 1
            if val_a == val_b:
                matching += 1
            else:
                differences[key] = (str(val_a)[:30], str(val_b)[:30])

    similarity = matching / total if total > 0 else 1.0
    return similarity, differences


def fingerprint_pset(pset_name, pset_props):
    return _hash_dict({"name": pset_name, "props": pset_props})


def _get_placement_origin(element, _failure_counter=None):
    """Get the world-space origin of an element's placement as (x,y,z).

    Args:
        element: An IfcProduct instance.
        _failure_counter: If provided, a list used as a mutable counter.
            Appends a (element_id, reason) tuple on failure for diagnostics.

    Returns:
        (x, y, z) tuple in model units, or None if unavailable.
    """
    try:
        op = getattr(element, "ObjectPlacement", None)
        if op is None:
            return None  # legitimately unplaced (e.g. IfcTypeProduct passed by mistake)
        mat = get_local_placement(op)
        return (mat[0][3], mat[1][3], mat[2][3])
    except Exception as e:
        if _failure_counter is not None:
            _failure_counter.append((element.id(), str(e)))
        return None


def _is_host_hosted_pair(type_a, type_b):
    """Check if two IFC types form a known host-hosted relationship."""
    pair = (type_a, type_b)
    reverse = (type_b, type_a)
    return pair in HOST_HOSTED_PAIRS or reverse in HOST_HOSTED_PAIRS


def _build_hosting_map(ifc):
    """Build a map of element_id -> host/parent element_id using
    IfcRelVoidsElement, IfcRelFillsElement, and IfcRelAggregates relationships.

    This captures:
    - Opening voids in walls/slabs (IfcRelVoidsElement)
    - Doors/windows filling openings (IfcRelFillsElement)
    - Aggregation parents (IfcRelAggregates): e.g. IfcElementAssembly
      aggregating beams/columns, IfcCurtainWall aggregating plates/members.

    The overlap check uses this to suppress false positives: co-located
    elements in a parent-child or sibling relationship are expected, not
    duplicates.
    """
    hosted_by = {}  # element_id -> host/parent element_id

    # Openings void elements
    for rel in ifc.by_type("IfcRelVoidsElement"):
        try:
            host = rel.RelatingBuildingElement
            opening = rel.RelatedOpeningElement
            hosted_by[opening.id()] = host.id()
        except Exception as exc:
            logger.debug("Suppressed exception: %s", exc)
            continue

    # Elements fill openings
    for rel in ifc.by_type("IfcRelFillsElement"):
        try:
            opening = rel.RelatingOpeningElement
            filler = rel.RelatedBuildingElement
            hosted_by[filler.id()] = opening.id()
            # Also chain: filler -> opening -> host
            if opening.id() in hosted_by:
                hosted_by[filler.id()] = hosted_by[opening.id()]
        except Exception as exc:
            logger.debug("Suppressed exception: %s", exc)
            continue

    # Aggregation: children point to their parent
    # (IfcElementAssembly → beams/columns, IfcCurtainWall → plates/members, etc.)
    for rel in ifc.by_type("IfcRelAggregates"):
        try:
            parent = rel.RelatingObject
            # Only track product-level aggregation, not spatial hierarchy
            if not parent.is_a("IfcProduct"):
                continue
            pid = parent.id()
            for child in _rel_children(rel):
                hosted_by[child.id()] = pid
        except Exception as exc:
            logger.debug("Suppressed exception: %s", exc)
            continue

    return hosted_by


def _fingerprint_props_for_type(te, ifc):
    """Create a property-based fingerprint for a type object, capturing
    its property sets, material, and key attributes beyond just the name."""
    payload = {}
    # Collect type psets
    try:
        payload["_psets"] = _clean_psets(get_psets(te))
    except Exception:
        payload["_psets"] = {}
    # Collect material
    try:
        m = get_material(te)
        if m:
            payload["_material"] = _serialise_entity(m, max_depth=SERIALISE_DEPTH["material"])
    except Exception as exc:
        logger.debug("Suppressed exception: %s", exc)
        pass
    # Key geometric/parametric attributes (excluding name and GUID)
    info = te.get_info()
    for key, val in info.items():
        if key in STRIP_KEYS or key in ("type", "Name", "Description", "Tag"):
            continue
        if isinstance(val, (int, float, bool, str)):
            payload[key] = val
    return _hash_dict(payload), payload


def _extract_quantities(element, psets=None):
    """Extract quantity values from BaseQuantities or common psets for QTO impact estimation.
    Returns dict with any found quantities (area, volume, length, count, weight).

    Args:
        element: An IfcProduct instance.
        psets: Optional pre-fetched psets dict (avoids redundant get_psets call).
    """
    quantities = {}
    try:
        if psets is None:
            psets = get_psets(element)
        for qset_name in ("BaseQuantities", "Qto_WallBaseQuantities",
                          "Qto_SlabBaseQuantities", "Qto_ColumnBaseQuantities",
                          "Qto_BeamBaseQuantities", "Qto_DoorBaseQuantities",
                          "Qto_WindowBaseQuantities", "Qto_CoveringBaseQuantities",
                          "Qto_CurtainWallQuantities"):
            if qset_name in psets:
                qs = psets[qset_name]
                for key, val in qs.items():
                    if key == "id" or val is None:
                        continue
                    key_lower = key.lower()
                    if any(k in key_lower for k in ("volume", "area", "length",
                                                      "width", "height", "weight",
                                                      "perimeter", "count", "gross", "net")):
                        quantities[key] = val
        if not quantities and "PSet_Revit_Dimensions" in psets:
            for key, val in psets["PSet_Revit_Dimensions"].items():
                if key == "id" or val is None:
                    continue
                quantities[key] = val
    except Exception as exc:
        logger.debug("Suppressed exception: %s", exc)
        pass
    return quantities


def _estimate_qto_impact(elements_list):
    """Given a list of duplicate elements, estimate the QTO impact.
    Returns a dict summarising the double-counted quantities."""
    impact = {}
    for el in elements_list:
        qs = _extract_quantities(el)
        if qs:
            n_redundant = len(elements_list) - 1
            impact["redundant_count"] = n_redundant
            impact["quantities_per_element"] = {}
            impact["estimated_double_counted"] = {}
            for key, val in qs.items():
                impact["quantities_per_element"][key] = val
                if isinstance(val, (int, float)):
                    impact["estimated_double_counted"][key] = round(val * n_redundant, 4)
            break
    return impact


# Known mappings from proxy names/psets to probable IFC types
_GERMAN_HINTS = {"stütze", "stuetze", "balken", "träger", "platte", "decke", "wand", "mauer", "tür", "tuer",
                 "fenster", "treppe", "geländer", "dach", "aufzug", "vorhangfassade", "möbel", "leuchte"}


def _hint_matches(keyword, text):
    """English keywords match whole words (plural allowed): 'light' matches
    'Light fitting' but not 'Highlight'. German keywords also match at the
    start or end of a compound ('Außenwand', 'Stützenfuß')."""
    import re
    k = re.escape(keyword)
    if keyword in _GERMAN_HINTS:
        return re.search(rf"(?<![^\W\d_]){k}|{k}(?![^\W\d_])", text) is not None
    return re.search(rf"(?<![^\W\d_]){k}(?:e?s)?(?![^\W\d_])", text) is not None


_PROXY_TYPE_HINTS = {
    # German terms (common in DACH-region Revit exports)
    "stütze": "IfcColumn", "stuetze": "IfcColumn", "column": "IfcColumn",
    "balken": "IfcBeam", "träger": "IfcBeam", "beam": "IfcBeam",
    "platte": "IfcSlab", "decke": "IfcSlab", "slab": "IfcSlab", "floor": "IfcSlab",
    "wand": "IfcWall", "wall": "IfcWall", "mauer": "IfcWall",
    "tür": "IfcDoor", "tuer": "IfcDoor", "door": "IfcDoor",
    "fenster": "IfcWindow", "window": "IfcWindow",
    "treppe": "IfcStair", "stair": "IfcStair",
    "geländer": "IfcRailing", "railing": "IfcRailing", "handrail": "IfcRailing",
    "dach": "IfcRoof", "roof": "IfcRoof",
    "aufzug": "IfcTransportElement", "elevator": "IfcTransportElement",
    "lift": "IfcTransportElement",
    "vorhangfassade": "IfcCurtainWall", "curtain": "IfcCurtainWall",
    "möbel": "IfcFurnishingElement", "furniture": "IfcFurnishingElement",
    "leuchte": "IfcLightFixture", "light": "IfcLightFixture",
}


def _guess_proxy_type(proxy):
    """Attempt to guess what IFC type a proxy should be based on its name,
    description, and property sets."""
    hints = []
    name = (getattr(proxy, "Name", "") or "").lower()
    desc = (getattr(proxy, "Description", "") or "").lower()
    tag = (getattr(proxy, "Tag", "") or "").lower()
    search_text = f"{name} {desc} {tag}"

    for keyword, ifc_type in _PROXY_TYPE_HINTS.items():
        if _hint_matches(keyword, search_text):
            hints.append(ifc_type)

    # Check pset names for hints
    try:
        psets = get_psets(proxy)
        for pname in psets:
            pname_lower = pname.lower()
            if "wall" in pname_lower:
                hints.append("IfcWall")
            elif "slab" in pname_lower or "floor" in pname_lower:
                hints.append("IfcSlab")
            elif "column" in pname_lower:
                hints.append("IfcColumn")
            elif "beam" in pname_lower:
                hints.append("IfcBeam")
            elif "door" in pname_lower:
                hints.append("IfcDoor")
            elif "window" in pname_lower:
                hints.append("IfcWindow")
    except Exception as exc:
        logger.debug("Suppressed exception: %s", exc)
        pass

    if hints:
        # Return most common suggestion
        return Counter(hints).most_common(1)[0][0]
    return None


def _resolve(code):
    """Look up the resolution strategy for a finding code."""
    return RESOLUTIONS.get(code, "")


# ─── Spatial grid index ──────────────────────────────────────────────────────


def _grid_key(origin, cell_size):
    """Return an integer grid cell key for a 3D origin point."""
    return (int(origin[0] // cell_size),
            int(origin[1] // cell_size),
            int(origin[2] // cell_size))


def _nearby_keys(key):
    """Return the 27 grid cells (self + 26 neighbours) around a key.
    This ensures elements near cell boundaries are compared to neighbours."""
    kx, ky, kz = key
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for dz in (-1, 0, 1):
                yield (kx + dx, ky + dy, kz + dz)


def build_spatial_grid(entries, cell_size, origin_fn=None):
    """Bucket a list of entries into a spatial grid.

    Args:
        entries: Iterable of items to bucket.
        cell_size: Grid cell size in model units (mm).
        origin_fn: Callable that extracts (x, y, z) from an entry.
            If None, the entry itself is assumed to be (element, origin).

    Returns:
        dict mapping grid_key -> list of entries in that cell.
    """
    grid = defaultdict(list)
    if origin_fn is None:
        origin_fn = lambda e: e[1]
    for entry in entries:
        origin = origin_fn(entry)
        if origin is not None:
            grid[_grid_key(origin, cell_size)].append(entry)
    return grid


def iter_grid_pairs(grid):
    """Yield all (entry_a, entry_b) pairs from the same or neighbouring cells.

    Each pair is yielded exactly once (by comparing cell keys and indices).
    This replaces O(n^2) brute-force pairwise with O(n * k) where k is the
    average number of elements per cell neighbourhood.
    """
    seen_pairs = set()
    for key, entries in grid.items():
        # Pairs within the same cell
        for i in range(len(entries)):
            for j in range(i + 1, len(entries)):
                yield entries[i], entries[j]
        # Pairs with neighbouring cells (only check cells with greater keys
        # to avoid yielding the same pair twice)
        for nkey in _nearby_keys(key):
            if nkey <= key:  # skip self and already-visited neighbours
                continue
            if nkey not in grid:
                continue
            for entry_a in entries:
                for entry_b in grid[nkey]:
                    yield entry_a, entry_b


# ─── Adaptive threshold computation ──────────────────────────────────────────

def _get_element_characteristic_dimension(element):
    """Estimate an element's characteristic dimension from BaseQuantities or
    bounding box. Returns dimension in mm, or None if unavailable."""
    try:
        psets = get_psets(element)
        for qset_name in ("BaseQuantities", "Qto_WallBaseQuantities",
                          "Qto_SlabBaseQuantities", "Qto_ColumnBaseQuantities",
                          "Qto_BeamBaseQuantities"):
            if qset_name not in psets:
                continue
            qs = psets[qset_name]
            # Try to get the largest spatial dimension
            dims = []
            for key in ("Length", "Width", "Height", "Depth", "Perimeter"):
                v = qs.get(key)
                if isinstance(v, (int, float)) and v > 0:
                    dims.append(v)
            if dims:
                return max(dims)
    except Exception as exc:
        logger.debug("Suppressed exception: %s", exc)
        pass
    return None


_CENTRE_SETTINGS = None
_REP_BOX_CACHE: dict = {}   # representation id -> local bounding box (min, max), model units; per file


def _corners(lo, hi):
    return [(x, y, z) for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])]


def _box_of(points):
    return (tuple(min(p[i] for p in points) for i in range(3)), tuple(max(p[i] for p in points) for i in range(3)))


def _rep_local_box(rep, unit_scale):
    """Bounding box of a representation in its own coordinates (model units).
    Mapped items reuse the cached box of their map's representation, so each
    map is tessellated once per file."""
    global _CENTRE_SETTINGS
    key = rep.id()
    if key in _REP_BOX_CACHE:
        return _REP_BOX_CACHE[key]
    box = None
    try:
        import numpy as np
        import ifcopenshell.util.placement as up
        if rep.Items and all(i.is_a("IfcMappedItem") for i in rep.Items):
            pts = []
            for it in rep.Items:
                sub = _rep_local_box(it.MappingSource.MappedRepresentation, unit_scale)
                if sub is not None:
                    m = np.array(up.get_mappeditem_transformation(it))
                    pts += [tuple((m @ np.array([*c, 1.0]))[:3]) for c in _corners(*sub)]
            box = _box_of(pts) if pts else None
        else:
            import ifcopenshell.geom
            if _CENTRE_SETTINGS is None:
                _CENTRE_SETTINGS = ifcopenshell.geom.settings()
                _CENTRE_SETTINGS.set("disable-opening-subtractions", True)
            v = ifcopenshell.geom.create_shape(_CENTRE_SETTINGS, rep).verts      # SI metres
            if v:
                box = (tuple(min(v[i::3]) / unit_scale for i in range(3)),
                       tuple(max(v[i::3]) / unit_scale for i in range(3)))
    except Exception as exc:
        logger.debug("Representation box unavailable for #%s: %s", key, exc)
    _REP_BOX_CACHE[key] = box
    return box


def _geometry_box_mm(element):
    """World-coordinate bounding box of the element's Body geometry, in mm, as
    (centre, size): the box of the local box's corners after the element's
    placement (decisions D-10 and D-11). None without geometry."""
    try:
        import numpy as np
        import ifcopenshell.util.placement as up
        import ifcopenshell.util.unit as uu
        pds = getattr(element, "Representation", None)
        if pds is None or not pds.Representations or getattr(element, "ObjectPlacement", None) is None:
            return None
        reps = [r for r in pds.Representations if r.RepresentationIdentifier == "Body"] or list(pds.Representations)
        scale = float(uu.calculate_unit_scale(element.file))
        box = _rep_local_box(reps[0], scale)
        if box is None:
            return None
        m = np.array(up.get_local_placement(element.ObjectPlacement))
        lo, hi = _box_of([tuple((m @ np.array([*c, 1.0]))[:3]) for c in _corners(*box)])
        k = scale * 1000.0
        centre = tuple(round((lo[i] + hi[i]) / 2.0 * k, 1) for i in range(3))
        size = tuple(round((hi[i] - lo[i]) * k, 1) for i in range(3))
        return centre, size
    except Exception as exc:
        logger.debug("Geometry box unavailable for #%s: %s", element.id(), exc)
        return None


def _mm_per_unit(ifc):
    """Millimetres per model length unit (1 for mm models, 1000 for metres, 304.8 for feet)."""
    try:
        import ifcopenshell.util.unit as uu
        return float(uu.calculate_unit_scale(ifc)) * 1000.0
    except Exception as exc:
        logger.debug("Unit scale unavailable, assuming millimetres: %s", exc)
        return 1.0


def _connected_port_pairs(ifc):
    """Pairs of ports joined by IfcRelConnectsPorts (decision D-06)."""
    pairs = set()
    for rel in ifc.by_type("IfcRelConnectsPorts"):
        a, b = getattr(rel, "RelatingPort", None), getattr(rel, "RelatedPort", None)
        if a is not None and b is not None:
            pairs.add(frozenset((a.id(), b.id())))
    return pairs


_CONNECTED_IDS_CACHE: dict = {}


def _collapse_connected_ports(elems, connected):
    """Drop ports that take part in a connection (decision D-06).

    A connection point is where the connected geometry puts it: the two
    ends of one connection coincide, and a zero-length fitting (coupling,
    union) puts two connections at one point, i.e. four ports.  None of
    these are duplicates.  Unconnected ports are still compared."""
    if not connected:
        return elems
    in_conn = _CONNECTED_IDS_CACHE.get(id(connected))
    if in_conn is None:                      # computed once per file, not per group
        in_conn = set().union(*connected)
        _CONNECTED_IDS_CACHE.clear()
        _CONNECTED_IDS_CACHE[id(connected)] = in_conn
    return [e for e in elems if e.id() not in in_conn]


def _unit_dir(ratios):
    """Direction ratios normalised to unit length and rounded to 1e-4."""
    n = math.sqrt(sum(float(v) ** 2 for v in ratios)) or 1.0
    return tuple(round(float(v) / n, 4) + 0.0 for v in ratios)


def _both_connected_ports(ctx, ia, ib):
    ids = ctx.__dict__.get("_connected_port_ids")
    if ids is None:
        ids = set().union(*ctx.connected_ports) if ctx.connected_ports else set()
        ctx.__dict__["_connected_port_ids"] = ids
    return ia in ids and ib in ids


def compute_adaptive_overlap_tolerance(products, mm_per_unit=1.0):
    """Compute per-type overlap tolerances based on element dimensions.

    For each IFC type, samples element dimensions and sets the tolerance
    as a fraction of the median characteristic dimension, clamped to
    [OVERLAP_MIN_MM, OVERLAP_MAX_MM].

    Returns: dict mapping ifc_type -> tolerance_mm, and a global fallback.
    """
    type_dims = defaultdict(list)
    for el in products:
        dim = _get_element_characteristic_dimension(el)
        if dim is not None and dim > 0:
            type_dims[el.is_a()].append(dim * mm_per_unit)   # in millimetres

    tolerances = {}
    all_dims = []
    for ifc_type, dims in type_dims.items():
        all_dims.extend(dims)
        dims_sorted = sorted(dims)
        median = dims_sorted[len(dims_sorted) // 2]
        tol = median * OVERLAP_TOLERANCE_FRACTION
        tol = max(OVERLAP_MIN_MM, min(OVERLAP_MAX_MM, tol))
        tolerances[ifc_type] = tol

    # Global fallback from all dimensions
    if all_dims:
        all_sorted = sorted(all_dims)
        global_median = all_sorted[len(all_sorted) // 2]
        global_tol = global_median * OVERLAP_TOLERANCE_FRACTION
        global_tol = max(OVERLAP_MIN_MM, min(OVERLAP_MAX_MM, global_tol))
    else:
        global_tol = FALLBACK_OVERLAP_TOLERANCE_MM

    return tolerances, global_tol


def compute_adaptive_name_threshold(type_names_by_schema):
    """Compute per-schema-type name similarity thresholds.

    For each schema type with >2 type definitions, computes all pairwise
    name similarities and sets the threshold at mean + 1 standard deviation.
    This flags pairs that are unusually similar for their type class.

    Returns: dict mapping schema_type -> threshold, and a global fallback.
    """
    thresholds = {}
    all_ratios = []

    for schema_type, names in type_names_by_schema.items():
        if len(names) < 3:
            continue
        ratios = []
        names_lower = [n.lower() for n in names]
        n = len(names_lower)
        if n <= 50:
            # Full pairwise for small groups
            for i in range(n):
                for j in range(i + 1, n):
                    r = SequenceMatcher(None, names_lower[i], names_lower[j]).ratio()
                    ratios.append(r)
        else:
            # Sample-based estimation for large groups (cap at ~1250 comparisons)
            import random
            sample_size = min(n, 50)
            # Seed per class so the sample does not depend on class order
            rng = random.Random(f"{RANDOM_SEED}:{schema_type}")
            sample_indices = rng.sample(range(n), sample_size)
            for ii in range(len(sample_indices)):
                for jj in range(ii + 1, len(sample_indices)):
                    si, sj = sample_indices[ii], sample_indices[jj]
                    r = SequenceMatcher(None, names_lower[si], names_lower[sj]).ratio()
                    ratios.append(r)
        if not ratios:
            continue
        all_ratios.extend(ratios)
        mean = sum(ratios) / len(ratios)
        variance = sum((r - mean) ** 2 for r in ratios) / len(ratios)
        std = math.sqrt(variance)
        # Threshold = mean + 1σ, but never below 0.80 or above 0.98
        threshold = max(0.80, min(0.98, mean + std))
        thresholds[schema_type] = threshold

    # Global fallback
    if all_ratios:
        global_mean = sum(all_ratios) / len(all_ratios)
        global_var = sum((r - global_mean) ** 2 for r in all_ratios) / len(all_ratios)
        global_std = math.sqrt(global_var)
        global_threshold = max(0.80, min(0.98, global_mean + global_std))
    else:
        global_threshold = FALLBACK_NAME_THRESHOLD

    return thresholds, global_threshold


def compute_adaptive_temporal_gap(timestamps):
    """Compute an adaptive temporal gap threshold from the distribution of
    modification timestamps in the file.

    Uses the median inter-event interval × TEMPORAL_GAP_MULTIPLIER.
    If timestamps are too uniform or sparse, falls back to FALLBACK_TEMPORAL_GAP_DAYS.

    Returns: gap threshold in seconds.
    """
    if len(timestamps) < 3:
        return FALLBACK_TEMPORAL_GAP_DAYS * 86400

    ts_sorted = sorted(set(timestamps))
    if len(ts_sorted) < 3:
        return FALLBACK_TEMPORAL_GAP_DAYS * 86400

    intervals = [ts_sorted[i+1] - ts_sorted[i] for i in range(len(ts_sorted) - 1)]
    intervals = [iv for iv in intervals if iv > 0]

    if not intervals:
        return FALLBACK_TEMPORAL_GAP_DAYS * 86400

    intervals_sorted = sorted(intervals)
    median_interval = intervals_sorted[len(intervals_sorted) // 2]

    # Threshold = multiplier × median, but at least 7 days and at most 365 days
    gap = median_interval * TEMPORAL_GAP_MULTIPLIER
    gap = max(7 * 86400, min(365 * 86400, gap))
    return gap


def _get_owner_history_dates(element):
    """Extract creation and modification timestamps from IfcOwnerHistory."""
    try:
        oh = getattr(element, "OwnerHistory", None)
        if oh is None:
            return None, None
        creation = getattr(oh, "CreationDate", None)
        change = getattr(oh, "LastModifiedDate", None)
        return creation, change
    except Exception:
        return None, None


def _get_phase_info(element):
    """Extract phase information from Revit phasing psets."""
    try:
        psets = get_psets(element)
        phasing = psets.get("PSet_Revit_Phasing", {})
        created = phasing.get("Phase Created", None)
        demolished = phasing.get("Phase Demolished", None)
        return created, demolished
    except Exception:
        return None, None



# ─── Per-file check functions ────────────────────────────────────────────────
# Each function takes a CheckContext and returns list[Finding].
# Registration order determines execution order in analyse_file.


@register_check("L1", "Identity violations")
def check_L1_identity(ctx):
    """1.1 Duplicate GlobalIds."""
    findings = []
    guid_map = defaultdict(list)
    # Only IfcRoot subtypes carry GlobalId — skip non-rooted entities
    for el in ctx.ifc.by_type("IfcRoot"):
        guid = el.GlobalId
        if guid:
            guid_map[guid].append(el)

    for guid, elems in guid_map.items():
        if len(elems) > 1:
            findings.append(Finding(
                level="2.1", code="DUP_GUID", severity="CRITICAL",
                message=f"Duplicate GlobalId {guid} on {len(elems)} entities",
                elements=[_el_tuple(e) for e in elems],
                resolution=_resolve("DUP_GUID"),
            ))
    return findings


@register_check("L2", "Semantic element duplication")
def check_L2_semantic(ctx):
    """2.1-2.4 Element fingerprint, overlap, proxy, and semantic duplicates."""
    findings = []
    ifc = ctx.ifc
    products = ctx.products
    report = ctx.report

    # 3.1 Fully identical elements
    fp_map = defaultdict(list)
    for el in products:
        try:
            fp, _ = ctx.get_fingerprint(el)
            fp_map[fp].append(el)
        except Exception as e:
            report.errors.append(f"Fingerprint error #{el.id()}: {e}")
            logger.debug("Fingerprint error on element #%d: %s", el.id(), e)

    for fp, elems in fp_map.items():
        elems = _collapse_connected_ports(elems, ctx.connected_ports)   # D-06
        if len(elems) > 1:
            detail = {}
            if ctx.qto:
                qto_impact = _estimate_qto_impact(elems)
                if qto_impact:
                    detail["qto_impact"] = qto_impact
            findings.append(Finding(
                level="3.1", code="DUP_ELEMENT", severity="AUTO",
                message=f"{len(elems)} identical {elems[0].is_a()} elements (fingerprint {fp})",
                elements=[_el_tuple(e) for e in elems],
                detail=detail,
                resolution=_resolve("DUP_ELEMENT"),
            ))

    # 3.2 Geometrically overlapping elements (grid-accelerated)
    ctx.hosting_map = _build_hosting_map(ifc)

    # Spatial structure types are not physical elements by IFC schema definition.

    # Elements that are aggregation parents (e.g. IfcElementAssembly grouping
    # beams/columns, IfcCurtainWall grouping plates/members) sit at the same
    # location as their children.  Skip them from overlap detection.
    aggregation_parents = set()
    for rel in ifc.by_type("IfcRelAggregates"):
        try:
            parent = rel.RelatingObject
            if parent.is_a("IfcProduct") and not parent.is_a("IfcSpatialStructureElement"):
                aggregation_parents.add(parent.id())
        except Exception as exc:
            logger.debug("Suppressed exception: %s", exc)
            continue

    type_placement = defaultdict(list)
    for el in products:
        if el.is_a() in OVERLAP_SKIP_SPATIAL:
            continue
        if el.id() in aggregation_parents:
            continue
        origin = ctx.get_position(el)      # D-10: geometry position when the placement is shared
        if origin:
            type_placement[el.is_a()].append((el, origin))

    # ── Density pre-check ──
    # For each type, count grid pairs up to a limit proportional to N.
    # If the count reaches N × threshold, the type is too densely packed
    # for meaningful overlap detection.  This replaces hardcoded skip lists
    # with a data-driven approach that catches rebar, dense proxies, etc.
    DENSITY_RATIO_THRESHOLD = 50.0   # pairs-per-element above this → skip

    hosting_map = ctx.hosting_map
    for ifc_type, entries in type_placement.items():
        n = len(entries)
        if n < 2:
            continue
        tol = ctx.overlap_tolerances.get(ifc_type, ctx.overlap_global)
        grid = build_spatial_grid(entries, cell_size=max(tol, 1.0))

        # Count pairs up to the skip threshold.  If we reach it, skip.
        pair_limit = int(n * DENSITY_RATIO_THRESHOLD) + 1
        sample_count = 0
        for _ in iter_grid_pairs(grid):
            sample_count += 1
            if sample_count >= pair_limit:
                break

        if sample_count >= pair_limit:
            logger.info(
                "Overlap skip: %s density ratio >= %.0f (%d elements, "
                ">= %d grid pairs, tol=%.1fmm) — too dense for pairwise comparison",
                ifc_type, DENSITY_RATIO_THRESHOLD, n, sample_count, tol)
            continue

        # Run the actual overlap detection.
        # (rebuild grid — iter_grid_pairs is a generator, already consumed)
        # Qualifying co-located pairs are unioned into equivalence groups so
        # that a cluster of N co-located elements is reported as ONE finding
        # rather than C(N,2) pairs (the previous behaviour, which caused
        # multi-million-finding blow-ups on dense models).
        grid = build_spatial_grid(entries, cell_size=max(tol, 1.0))
        uf = _UnionFind()
        el_by_id = {}
        pair_dist = {}
        for (el_a, orig_a), (el_b, orig_b) in iter_grid_pairs(grid):
            dist = math.sqrt(sum((a - b) ** 2 for a, b in zip(orig_a, orig_b)))
            if dist >= tol:
                continue
            # Co-location at the model origin (0,0,0) is almost always a
            # shared-placement default rather than a genuine clash — skip.
            if _origin_is_zero(orig_a) and _origin_is_zero(orig_b):
                continue
            if not ctx.geom_close(el_a, el_b, max(tol, 1.0)):
                continue   # D-10: placements coincide, geometry does not
            try:
                fp_a, _ = ctx.get_fingerprint(el_a)
                fp_b, _ = ctx.get_fingerprint(el_b)
                if fp_a == fp_b:
                    continue  # exact duplicates are reported by 3.1 DUP_ELEMENT
                sem_a, sem_b = _semantic_fp_cached(ctx, el_a), _semantic_fp_cached(ctx, el_b)
                if sem_a is not None and sem_a == sem_b:
                    continue  # semantic duplicates are reported by 3.4 SEMANTIC_DUP
            except Exception as exc:
                logger.debug("Suppressed exception: %s", exc)
                continue
            id_a, id_b = el_a.id(), el_b.id()
            if _both_connected_ports(ctx, id_a, id_b):
                continue  # D-06: connection points
            # Skip parent-child pairs (hosting, voiding, filling)
            if hosting_map.get(id_a) == id_b or hosting_map.get(id_b) == id_a:
                continue
            # Skip siblings under the same aggregation parent
            parent_a = hosting_map.get(id_a)
            parent_b = hosting_map.get(id_b)
            if parent_a is not None and parent_a == parent_b:
                continue
            el_by_id[id_a] = el_a
            el_by_id[id_b] = el_b
            uf.union(id_a, id_b)
            key = (id_a, id_b) if id_a < id_b else (id_b, id_a)
            pair_dist[key] = dist

        for group_ids in uf.groups():
            group_els = [el_by_id[i] for i in group_ids if i in el_by_id]
            if len(group_els) < 2:
                continue
            gset = set(group_ids)
            dists = [d for (a, b), d in pair_dist.items() if a in gset and b in gset]
            min_d = min(dists) if dists else 0.0
            max_d = max(dists) if dists else 0.0
            detail = {"group_size": len(group_els),
                      "min_distance_mm": round(min_d, 1),
                      "max_distance_mm": round(max_d, 1),
                      "tolerance_mm": round(tol, 1)}
            if ctx.qto:
                qto_impact = _estimate_qto_impact(group_els)
                if qto_impact:
                    detail["qto_impact"] = qto_impact
            findings.append(Finding(
                level="3.2", code="OVERLAP_ELEMENT", severity="AUTO",
                message=(f"{len(group_els)} co-located {ifc_type} elements "
                         f"within {tol:.1f}mm"),
                elements=[_el_tuple(e) for e in group_els],
                detail=detail,
                resolution=_resolve("OVERLAP_ELEMENT"),
            ))

    # 3.3 Redundant proxy elements
    typed_fps = {}
    proxy_fps = {}
    for el in products:
        try:
            rep_fp = ctx.get_rep_fingerprint(el)
            if rep_fp is None:
                continue
            origin = ctx.get_position(el)
            loc_key = (rep_fp, str(origin))
            if el.is_a("IfcBuildingElementProxy"):
                proxy_fps[loc_key] = el
            else:
                typed_fps[loc_key] = el
        except Exception as exc:
            logger.debug("Suppressed exception: %s", exc)
            continue

    for key, proxy in proxy_fps.items():
        if key in typed_fps:
            typed_el = typed_fps[key]
            findings.append(Finding(
                level="3.3", code="REDUNDANT_PROXY", severity="WARNING",
                message=f"IfcBuildingElementProxy duplicates typed element {typed_el.is_a()}",
                elements=[_el_tuple(proxy), _el_tuple(typed_el)],
            ))

    # 3.4 Semantic duplicates
    # Skip elements already reported by 3.1 and 3.3 (3.2 leaves
    # semantically equal pairs to 3.4).
    reported_ids = set()
    for f in findings:
        if f.level in ("3.1", "3.3"):
            for eid, _, _, _ in f.elements:
                reported_ids.add(eid)

    sem_fp_map = defaultdict(list)
    for el in products:
        if el.id() in reported_ids:
            continue
        try:
            sfp, spayload = semantic_fingerprint_element(el, psets=ctx.get_psets(el))
            sem_fp_map[sfp].append((el, spayload))
        except Exception as exc:
            logger.debug("Suppressed exception: %s", exc)
            continue

    for sfp, entries in sem_fp_map.items():
        if len(entries) < 2:
            continue
        elems = [e[0] for e in entries]
        try:
            syntactic_fps = set()
            for el in elems:
                fp, _ = ctx.get_fingerprint(el)
                syntactic_fps.add(fp)
            if len(syntactic_fps) == 1:
                continue
        except Exception as exc:
            logger.debug("Suppressed exception: %s", exc)
            continue

        origins = []
        for el in elems:
            orig = ctx.get_position(el)
            origins.append(orig)

        # elements within 100 mm of each other (union of neighbouring
        # pairs), instead of fixed 100 mm cells whose boundaries split
        # elements a few millimetres apart
        located = [(el, orig) for el, orig in zip(elems, origins) if orig is not None]
        uf_loc = _UnionFind()
        by_id_loc = {el.id(): el for el, _ in located}
        for el, _ in located:
            uf_loc.find(el.id())
        # the class tolerance of 3.2 (2% of the median element size,
        # 1-200 mm) instead of a fixed 100 mm, which merged thin parts and
        # layers whose centres lie a few centimetres apart
        tol_loc = ctx.overlap_tolerances.get(elems[0].is_a(), ctx.overlap_global) if elems else 100.0
        grid_loc = build_spatial_grid(located, max(tol_loc, 1.0), origin_fn=lambda e: e[1])
        for (ea, oa), (eb, ob) in iter_grid_pairs(grid_loc):
            if math.dist(oa, ob) <= tol_loc:
                uf_loc.union(ea.id(), eb.id())
        co_located_groups = {i: [by_id_loc[x] for x in sorted(g)] for i, g in enumerate(uf_loc.groups())}

        for loc, raw_group in co_located_groups.items():
            for group in _semantic_clusters(ctx, raw_group):
              findings.append(Finding(
                level="3.4", code="SEMANTIC_DUP", severity="AUTO",
                message=f"{len(group)} semantically equivalent {group[0].is_a()} elements "
                        f"at same location (different syntactic representation)",
                elements=[_el_tuple(e) for e in group],
                detail={"semantic_fingerprint": sfp,
                        "syntactically_different": True},
                resolution=_resolve("SEMANTIC_DUP"),
              ))

    return findings


@register_check("L2-temporal", "Temporal duplication")
def check_L2_temporal(ctx):
    """2.6 Superseded elements and 2.7 Phase conflicts."""
    findings = []
    ifc = ctx.ifc
    products = ctx.products
    report = ctx.report

    # 3.6 Superseded elements
    timestamp_entries = []
    for el in products:
        origin = ctx.get_position(el)
        if origin is None:
            continue
        creation, modification = _get_owner_history_dates(el)
        if creation is not None or modification is not None:
            timestamp_entries.append((el, origin, creation, modification))

    all_ts = set()
    for _, _, c, m in timestamp_entries:
        if c is not None:
            all_ts.add(c)
        if m is not None:
            all_ts.add(m)

    if len(all_ts) > 1:
        ts_list = [t for t in all_ts if t is not None]
        temporal_gap_threshold = compute_adaptive_temporal_gap(ts_list)
        temporal_gap_days = temporal_gap_threshold / 86400
        report.adaptive_thresholds["temporal_gap_days"] = round(temporal_gap_days, 1)
        report.adaptive_thresholds["unique_timestamps"] = len(all_ts)

        ts_by_type = defaultdict(list)
        for el, origin, creation, modification in timestamp_entries:
            ts_by_type[el.is_a()].append((el, origin, creation, modification))

        for ifc_type, entries in ts_by_type.items():
            tol = ctx.overlap_tolerances.get(ifc_type, ctx.overlap_global)
            grid = build_spatial_grid(entries, cell_size=max(tol, 1.0),
                                      origin_fn=lambda e: e[1])
            for entry_a, entry_b in iter_grid_pairs(grid):
                el_a, orig_a, cr_a, mod_a = entry_a
                el_b, orig_b, cr_b, mod_b = entry_b
                dist = math.sqrt(sum((a - b) ** 2 for a, b in zip(orig_a, orig_b)))
                if dist > tol:
                    continue
                if _both_connected_ports(ctx, el_a.id(), el_b.id()):
                    continue  # D-06
                if not ctx.geom_close(el_a, el_b, max(tol, 1.0)):
                    continue  # D-10
                ts_a = mod_a or cr_a
                ts_b = mod_b or cr_b
                if ts_a is None or ts_b is None:
                    continue
                diff_seconds = abs(ts_a - ts_b)
                if diff_seconds > temporal_gap_threshold:
                    older = el_a if (ts_a < ts_b) else el_b
                    newer = el_b if (ts_a < ts_b) else el_a
                    older_ts = min(ts_a, ts_b)
                    newer_ts = max(ts_a, ts_b)
                    days_apart = diff_seconds / 86400
                    findings.append(Finding(
                        level="3.6", code="SUPERSEDED_ELEMENT", severity="AUTO",
                        message=f"Co-located {ifc_type} elements with timestamps "
                                f"{days_apart:.0f} days apart — older may be superseded "
                                f"(adaptive threshold: {temporal_gap_days:.0f} days)",
                        elements=[_el_tuple(older), _el_tuple(newer)],
                        detail={"days_apart": round(days_apart, 1),
                                "older_timestamp": older_ts,
                                "newer_timestamp": newer_ts,
                                "adaptive_gap_days": round(temporal_gap_days, 1)},
                        resolution=_resolve("SUPERSEDED_ELEMENT"),
                    ))

    # 3.7 Phase conflicts
    for el in products:
        phase_created, phase_demolished = _get_phase_info(el)
        if phase_demolished and phase_demolished != "None":
            findings.append(Finding(
                level="3.7", code="PHASE_CONFLICT", severity="INFO",
                message=f"{el.is_a()} '{getattr(el, 'Name', '?')}' has Phase Demolished = "
                        f"'{phase_demolished}' — may be a superseded element in the export",
                elements=[_el_tuple(el)],
                detail={"phase_created": phase_created,
                        "phase_demolished": phase_demolished},
                resolution=_resolve("PHASE_CONFLICT"),
            ))

    return findings


@register_check("L3", "Type definitions and classification")
def check_L3_types(ctx):
    """3.1-3.5 Type duplicates, near-duplicates, orphans, proxy classification."""
    findings = []
    ifc = ctx.ifc
    products = ctx.products
    report = ctx.report
    ctx.type_products = ifc.by_type("IfcTypeProduct")

    # 5.1 Identical type definitions
    type_fp_map = defaultdict(list)
    for te in ctx.type_products:
        try:
            fp, _ = fingerprint_type_object(te)
            type_fp_map[fp].append(te)
        except Exception as e:
            report.errors.append(f"Type fingerprint error #{te.id()}: {e}")
            logger.debug("Type fingerprint error on #%d: %s", te.id(), e)

    for fp, types in type_fp_map.items():
        if len(types) > 1:
            findings.append(Finding(
                level="5.1", code="DUP_TYPE", severity="WARNING",
                message=f"{len(types)} identical {types[0].is_a()} type definitions",
                elements=[_el_tuple(t) for t in types],
            ))

    # 5.2 Near-duplicate types
    by_schema_type = defaultdict(list)
    for te in ctx.type_products:
        by_schema_type[te.is_a()].append(te)

    type_names_by_schema = {}
    for schema_type, types in by_schema_type.items():
        names = [getattr(t, "Name", "") or "" for t in types]
        names = [n for n in names if n]
        if names:
            type_names_by_schema[schema_type] = names
    name_thresholds, name_global_threshold = compute_adaptive_name_threshold(type_names_by_schema)
    report.adaptive_thresholds["name_thresholds"] = {k: round(v, 3) for k, v in name_thresholds.items()}
    report.adaptive_thresholds["name_global_threshold"] = round(name_global_threshold, 3)
    logger.debug("Adaptive name similarity: global=%.3f, %d per-schema thresholds",
                 name_global_threshold, len(name_thresholds))

    type_prop_fps = {}
    for te in ctx.type_products:
        try:
            pfp, _ = _fingerprint_props_for_type(te, ifc)
            type_prop_fps[te.id()] = pfp
        except Exception:
            type_prop_fps[te.id()] = None

    # Pre-compute full type fingerprints (avoids redundant calls inside O(N²) loop)
    type_full_fps = {}
    for te in ctx.type_products:
        try:
            fp, _ = fingerprint_type_object(te)
            type_full_fps[te.id()] = fp
        except Exception:
            type_full_fps[te.id()] = None

    # Near-duplicate type names within one schema type form *families* (e.g.
    # 'Conduits_D1:...', 'Conduits_D2:...', ... differing only by an index).
    # A naive pairwise pass emits C(N,2) findings per family — the dominant
    # source of the 3.2 finding-count blow-up (a single 18M-entity federated
    # model produced >10M pairwise findings). Two mechanisms bound this:
    #   1) Canonical-key pre-grouping collapses each family (digit-runs → '#',
    #      case/whitespace normalised) in O(N) without any SequenceMatcher call.
    #   2) SequenceMatcher runs only across one representative per canonical
    #      family (O(G²), G = distinct families), catching cross-family
    #      near-duplicates that share no canonical key.
    # Matches are unioned and each connected cluster is reported as ONE finding
    # (mirrors the 2.2 _UnionFind cluster-collapse), so output is O(clusters).
    #
    # Types that are *fully* identical (shared full fingerprint) are already
    # reported by 5.1 (DUP_TYPE); exclude them here to avoid double-counting.
    _full_fp_counts = Counter(fp for fp in type_full_fps.values() if fp is not None)
    dup_fp_ids = {tid for tid, fp in type_full_fps.items()
                  if fp is not None and _full_fp_counts[fp] > 1}

    for schema_type, types in by_schema_type.items():
        name_threshold = name_thresholds.get(schema_type, name_global_threshold)
        n_types = len(types)
        raw_names = [(getattr(t, "Name", "") or "") for t in types]
        low_names = [n.lower() for n in raw_names]
        named_idx = [i for i in range(n_types)
                     if low_names[i] and types[i].id() not in dup_fp_ids]
        if len(named_idx) < 2:
            continue

        # (1) canonical-key families — index positions grouped by normalised name
        canon_groups = defaultdict(list)
        for i in named_idx:
            key = re.sub(r"\s+", " ", re.sub(r"\d+", "#", low_names[i])).strip()
            canon_groups[key].append(i)

        uf = _UnionFind()
        for members in canon_groups.values():
            first = members[0]
            for k in members[1:]:
                uf.union(first, k)

        # (2) cross-family comparison across one representative per canonical key
        reps = [members[0] for members in canon_groups.values()]
        for a in range(len(reps)):
            i = reps[a]
            ni = low_names[i]
            len_i = len(ni)
            for b in range(a + 1, len(reps)):
                j = reps[b]
                nj = low_names[j]
                len_min = min(len_i, len(nj))
                len_sum = len_i + len(nj)
                # length-ratio pre-filter: ratio() ≤ 2·min/(sum)
                if len_sum > 0 and (2.0 * len_min / len_sum) < name_threshold:
                    continue
                if SequenceMatcher(None, ni, nj).ratio() >= name_threshold:
                    uf.union(i, j)

        # (3) emit one finding per cluster (size >=  2)
        for cluster in uf.groups():
            if len(cluster) < 2:
                continue
            cluster.sort()
            pfps = {type_prop_fps.get(types[k].id()) for k in cluster}
            props_identical = (len(pfps) == 1 and None not in pfps)
            distinct_names = {raw_names[k] for k in cluster}
            exact_name_dup = len(distinct_names) < len(cluster)
            # Shared properties → genuine merge candidate (WARNING). Differing
            # properties → naming-collision / parametric family variants that
            # are legitimately distinct (INFO-LOW). Collapsing to these two
            # bands also removes the earlier per-pair WARNING/INFO/INFO-LOW
            # ambiguity where one code spanned three bands.
            band = "WARNING" if props_identical else "INFO-LOW"
            qualifier = "same properties" if props_identical else "different properties"
            sev, scores, pri = compose_severity(band, "NEAR_DUP_TYPE")
            examples = sorted(distinct_names)[:3]
            ex = ", ".join(f"'{e}'" for e in examples)
            if len(distinct_names) > len(examples):
                ex += ", …"
            if exact_name_dup and len(distinct_names) == 1:
                msg = (f"{len(cluster)} types named '{examples[0]}' "
                       f"(name similarity 100%, {qualifier})")
                sim = 1.0
            else:
                msg = (f"{len(cluster)} near-duplicate types "
                       f"(name similarity >= {name_threshold:.0%}, {qualifier}): {ex}")
                sim = round(name_threshold, 3)
            findings.append(Finding(
                level="5.2", code="NEAR_DUP_TYPE", severity=sev,
                message=msg,
                elements=[_el_tuple(types[k]) for k in cluster],
                detail={"name_similarity": sim,
                        "group_size": len(cluster),
                        "distinct_names": len(distinct_names),
                        "props_identical": props_identical,
                        "exact_name_dup": exact_name_dup,
                        "adaptive_threshold": round(name_threshold, 3)},
                impact_scores={**scores, "_priority": pri},
            ))

    # 5.3 Orphaned type duplicates (uses precomputed ctx.type_instance_count)
    for te in ctx.type_products:
        if ctx.type_instance_count.get(te.id(), 0) == 0:
            findings.append(Finding(
                level="5.3", code="ORPHAN_TYPE", severity="INFO",
                message=f"Orphaned type with no instances: {te.is_a()} '{getattr(te, 'Name', '?')}'",
                elements=[_el_tuple(te)],
            ))

    # 4.1 Misclassified proxies (depends on 3.3 findings via ctx.prior_findings)
    proxies = [p for p in products if p.is_a("IfcBuildingElementProxy")]
    l23_proxy_ids = set()
    for f in ctx.prior_findings:
        if f.level == "3.3":
            for eid, guid, name, etype in f.elements:
                if etype == "IfcBuildingElementProxy":
                    l23_proxy_ids.add(eid)

    for proxy in proxies:
        if proxy.id() in l23_proxy_ids:
            continue
        suggested_type = _guess_proxy_type(proxy)
        if suggested_type:
            proxy_name = getattr(proxy, "Name", None) or "?"
            findings.append(Finding(
                level="4.1", code="MISCLASS_PROXY", severity="WARNING",
                message=f"IfcBuildingElementProxy '{proxy_name}' likely should be {suggested_type}",
                elements=[_el_tuple(proxy)],
                detail={"suggested_type": suggested_type,
                        "proxy_name": proxy_name},
            ))

    # 4.2 Proxy ratio
    if products:
        total_proxies = len(proxies)
        proxy_ratio = total_proxies / len(products)
        if proxy_ratio > PROXY_RATIO_INFO:
            band = "WARNING" if proxy_ratio > PROXY_RATIO_WARNING else "INFO"
            sev, scores, pri = compose_severity(band, "HIGH_PROXY_RATIO")
            findings.append(Finding(
                level="4.2", code="HIGH_PROXY_RATIO", severity=sev,
                message=f"{total_proxies}/{len(products)} products ({proxy_ratio:.1%}) are "
                        f"IfcBuildingElementProxy — indicates systematic classification gaps",
                detail={"proxy_count": total_proxies,
                        "product_count": len(products),
                        "proxy_ratio": round(proxy_ratio, 4)},
                impact_scores={**scores, "_priority": pri},
            ))

    return findings


@register_check("L4", "Properties and quantities")
def check_L4_properties(ctx):
    """6.1-6.7 Duplicate psets, contradictory props, shared psets, quantities, synonyms, redundant instance and type psets."""
    findings = []
    ifc = ctx.ifc
    products = ctx.products

    # Build element -> pset map (stored on ctx for downstream reuse)
    el_pset_map = defaultdict(list)
    for rel in ifc.by_type("IfcRelDefinesByProperties"):
        pdef = rel.RelatingPropertyDefinition
        pname = getattr(pdef, "Name", None)
        if not pname:
            continue
        is_pset = pdef.is_a("IfcPropertySet")
        is_qset = pdef.is_a("IfcElementQuantity")
        if not (is_pset or is_qset):
            continue
        try:
            props = {}
            if is_pset:
                for p in pdef.HasProperties:
                    val = getattr(p, "NominalValue", None)
                    props[p.Name] = val.wrappedValue if val else None
            elif is_qset:
                for q in pdef.Quantities:
                    for attr in ("LengthValue", "AreaValue", "VolumeValue", "CountValue", "WeightValue"):
                        v = getattr(q, attr, None)
                        if v is not None:
                            props[q.Name] = v
                            break
        except Exception as exc:
            logger.debug("Suppressed exception: %s", exc)
            props = {}

        for el in _rel_children(rel):
            el_pset_map[el.id()].append({
                "name": pname, "kind": "pset" if is_pset else "qset",
                "entity_id": pdef.id(), "props": props,
            })
    ctx.el_pset_map = el_pset_map

    # 6.1 Duplicate pset names on single element + 4.2 Contradictory props
    for eid, psets in el_pset_map.items():
        name_groups = defaultdict(list)
        for ps in psets:
            name_groups[(ps["name"], ps["kind"])].append(ps)
        for (pname, kind), group in name_groups.items():
            if kind != "pset":
                continue  # duplicate quantity sets are reported by 6.4 only
            if len(group) > 1:
                el = ifc.by_id(eid)
                findings.append(Finding(
                    level="6.1", code="DUP_PSET_ON_ELEMENT", severity="WARNING",
                    message=f"Element has {len(group)} '{pname}' ({kind}) attached",
                    elements=[_el_tuple(el)],
                    detail={"pset_name": pname, "count": len(group),
                            "entity_ids": [g["entity_id"] for g in group]},
                ))
                if len(group) >= 2:
                    for k in range(len(group)):
                        for m in range(k + 1, len(group)):
                            pa, pb = group[k]["props"], group[m]["props"]
                            common_keys = set(pa) & set(pb)
                            conflicts = {key: (pa[key], pb[key]) for key in common_keys if pa[key] != pb[key]}
                            if conflicts:
                                findings.append(Finding(
                                    level="6.2", code="CONTRADICTORY_PROPS", severity="AUTO",
                                    message=f"Contradictory values in '{pname}' on element #{eid}",
                                    elements=[_el_tuple(el)],
                                    detail={"pset_name": pname, "conflicts": {k: list(v) for k, v in conflicts.items()}},
                                ))

    # 6.3 Shared identical psets across elements
    # duplication means two or more DISTINCT property set
    # entities with identical content. One set entity related to several
    # elements (one IfcRelDefinesByProperties) is reuse, and sets inherited
    # from a type are not instance-level copies, so neither is reported.
    product_ids = {el.id() for el in products}
    pset_groups = defaultdict(lambda: defaultdict(set))  # (name, fp) -> {pset entity id: {element ids}}
    for eid, psets in el_pset_map.items():
        if eid not in product_ids:
            continue
        for ps in psets:
            if ps["kind"] != "pset":
                continue
            pfp = fingerprint_pset(ps["name"], ps["props"])
            pset_groups[(ps["name"], pfp)][ps["entity_id"]].add(eid)

    el_type_map = ctx.el_type_map  # precomputed in analyse_file

    for (pname, pfp), by_entity in pset_groups.items():
        if len(by_entity) < 2:
            continue
        elems = [ifc.by_id(i) for i in sorted(set().union(*by_entity.values()))]
        if len(elems) > 1:
            is_revit_system = pname in REVIT_SYSTEM_PSETS
            type_ids = set()
            for e in elems:
                tid = el_type_map.get(e.id())
                type_ids.add(tid)

            all_same_type = len(type_ids) == 1 and None not in type_ids
            mixed_types = len(type_ids - {None}) > 1

            if is_revit_system:
                band = "INFO-LOW"
                sharing_kind = "revit_system"
                resolution_code = "SHARED_PSET"
            elif all_same_type:
                band = "INFO-LOW"
                sharing_kind = "structural"
                resolution_code = "SHARED_PSET_STRUCTURAL"
            elif mixed_types:
                band = "INFO"
                sharing_kind = "accidental"
                resolution_code = "SHARED_PSET_ACCIDENTAL"
            else:
                band = "INFO"
                sharing_kind = "untyped"
                resolution_code = "SHARED_PSET_ACCIDENTAL"

            sev, scores, pri = compose_severity(band, resolution_code)

            label_map = {
                "revit_system": "Revit system pset",
                "structural": "structural sharing — same type",
                "accidental": "cross-type sharing — review needed",
                "untyped": "shared across untyped elements",
            }

            findings.append(Finding(
                level="6.3", code=resolution_code, severity=sev,
                message=f"'{pname}' with identical values shared across {len(elems)} elements "
                        f"[{label_map[sharing_kind]}]",
                elements=[_el_tuple(e) for e in elems],
                detail={"pset_name": pname, "fingerprint": pfp,
                        "distinct_sets": len(by_entity),
                        "sharing_kind": sharing_kind,
                        "is_revit_system": is_revit_system,
                        "distinct_types": len(type_ids - {None}),
                        "all_same_type": all_same_type},
                resolution=_resolve(resolution_code),
                impact_scores={**scores, "_priority": pri},
            ))

    # 6.4 Duplicate quantity sets on single element
    for eid, psets in el_pset_map.items():
        qsets = [ps for ps in psets if ps["kind"] == "qset"]
        qname_groups = defaultdict(list)
        for qs in qsets:
            qname_groups[qs["name"]].append(qs)
        for qname, group in qname_groups.items():
            if len(group) > 1:
                el = ifc.by_id(eid)
                findings.append(Finding(
                    level="6.4", code="DUP_QSET_ON_ELEMENT", severity="WARNING",
                    message=f"Element has {len(group)} '{qname}' quantity sets",
                    elements=[_el_tuple(el)],
                    detail={"qset_name": qname, "count": len(group)},
                ))

    # 6.5 Property normalisation conflicts
    for eid, psets_list in el_pset_map.items():
        for ps in psets_list:
            if ps["kind"] != "pset":
                continue
            raw_props = ps["props"]
            canonical_map = defaultdict(list)
            for raw_name, val in raw_props.items():
                if raw_name == "id":
                    continue
                canon = _normalise_property_name(raw_name)
                canonical_map[canon].append((raw_name, val))
            for canon, entries in canonical_map.items():
                if len(entries) < 2:
                    continue
                raw_names = [e[0] for e in entries]
                values = [e[1] for e in entries]
                norm_values = [_normalise_property_value(v) for v in values]
                unique_norm = set(str(nv) for nv in norm_values)
                el = ifc.by_id(eid)
                if len(unique_norm) == 1:
                    findings.append(Finding(
                        level="6.5", code="SYNONYM_PROPS", severity="INFO",
                        message=f"Properties {raw_names} on element are synonyms "
                                f"of '{canon}' with equivalent values",
                        elements=[_el_tuple(el)],
                        detail={"canonical_name": canon,
                                "raw_names": raw_names,
                                "pset_name": ps["name"]},
                        resolution="SEMI: Consolidate synonym properties to the canonical "
                                   "IFC property name; tools that read the other names lose them.",
                    ))
                else:
                    findings.append(Finding(
                        level="6.5", code="SYNONYM_CONFLICT", severity="WARNING",
                        message=f"Properties {raw_names} are synonyms of '{canon}' "
                                f"but have conflicting values: {values}",
                        elements=[_el_tuple(el)],
                        detail={"canonical_name": canon,
                                "raw_names": raw_names,
                                "values": [str(v) for v in values],
                                "pset_name": ps["name"]},
                        resolution="MANUAL: Resolve conflicting values for semantically "
                                   "equivalent properties.",
                    ))

    # 6.6 Redundant instance psets — instance-level properties that duplicate
    #     type-level properties with identical values.  Since IFC inheritance
    #     means the type pset is used when the instance pset is absent, these
    #     instance psets add nothing and can be safely removed.
    # Cache type psets by type_id to avoid re-fetching for each instance
    _type_psets_cache = {}
    for el in products:
        tid = el_type_map.get(el.id())
        if tid is None:
            continue
        te = ifc.by_id(tid)
        try:
            if tid not in _type_psets_cache:
                _type_psets_cache[tid] = _clean_psets(get_psets(te))
            type_psets = _type_psets_cache[tid]
            # the instance's OWN sets only. ctx.get_psets merges in the
            # type's sets (inheritance), which made every type-only set look
            # like an instance set repeating the type (bench N-6.6b).
            instance_psets = _clean_psets(get_psets(el, should_inherit=False))
        except Exception as exc:
            logger.debug("Suppressed exception: %s", exc)
            continue
        if not type_psets or not instance_psets:
            continue

        for pset_name, inst_props in instance_psets.items():
            if pset_name not in type_psets:
                continue
            type_props = type_psets[pset_name]
            # Compare property by property (excluding 'id' keys)
            redundant_props = []
            for prop_name, inst_val in inst_props.items():
                if prop_name == "id":
                    continue
                type_val = type_props.get(prop_name)
                if type_val is not None and inst_val == type_val:
                    redundant_props.append(prop_name)

            if redundant_props and len(redundant_props) == len(
                    [k for k in inst_props if k != "id"]):
                # All instance properties in this pset duplicate their type values
                findings.append(Finding(
                    level="6.6", code="REDUNDANT_INSTANCE_PSET", severity="INFO",
                    message=f"Instance pset '{pset_name}' on {el.is_a()} "
                            f"'{getattr(el, 'Name', '?')}' fully duplicates "
                            f"type-level values ({len(redundant_props)} properties)",
                    elements=[_el_tuple(el)],
                    detail={"pset_name": pset_name,
                            "redundant_properties": redundant_props,
                            "type_name": getattr(te, "Name", "?"),
                            "type_id": te.id()},
                    resolution=_resolve("REDUNDANT_INSTANCE_PSET"),
                ))

    # 6.7 Identical property sets copied on several types
    # Two or more types each carry their own IfcPropertySet entity with
    # identical content. IFC4 and later only: there one set may be shared by
    # several types (DefinesType SET [0:?]); in IFC2X3 DefinesType is
    # SET [0:1], so separate copies are required and nothing is reported.
    if not (ifc.schema or "").upper().startswith("IFC2X3"):
        type_sets = defaultdict(lambda: defaultdict(set))  # (name, fp) -> {set id: {type ids}}
        for t in ifc.by_type("IfcTypeObject"):
            for pd in (getattr(t, "HasPropertySets", None) or []):
                if not pd.is_a("IfcPropertySet") or not pd.Name:
                    continue
                props = {}
                for pr in pd.HasProperties or []:
                    val = getattr(pr, "NominalValue", None)
                    props[pr.Name] = val.wrappedValue if val is not None else None
                type_sets[(pd.Name, fingerprint_pset(pd.Name, props))][pd.id()].add(t.id())
        for (pname, pfp), by_set in type_sets.items():
            type_ids = set().union(*by_set.values())
            if len(by_set) < 2 or len(type_ids) < 2:
                continue
            types = [ifc.by_id(i) for i in sorted(type_ids)]
            sev, scores, pri = compose_severity("INFO", "SHARED_TYPE_PSET")
            findings.append(Finding(
                level="6.7", code="SHARED_TYPE_PSET", severity=sev,
                message=f"'{pname}' copied with identical values on {len(types)} types "
                        f"({len(by_set)} separate sets; one shared set would do)",
                elements=[_el_tuple(t) for t in types],
                detail={"pset_name": pname, "fingerprint": pfp, "distinct_sets": len(by_set)},
                resolution=_resolve("SHARED_TYPE_PSET"),
                impact_scores={**scores, "_priority": pri},
            ))

    return findings


@register_check("L5", "Geometric representation")
def check_L5_geometry(ctx):
    """5.1-5.3 Identical geometry, redundant rep contexts, duplicate mapped items."""
    findings = []
    ifc = ctx.ifc
    products = ctx.products

    # 8.1 + 5.2 — single pass over products for representation checks
    rep_fp_map = defaultdict(list)
    for el in products:
        # Geometry already shared through IfcMappedItem is reuse, not duplication
        rfp = None if _is_mapped_reuse(el) else ctx.get_rep_fingerprint(el)
        if rfp:
            rep_fp_map[(el.is_a(), rfp)].append(el)

        # 8.2 Redundant representation contexts on single element
        rep = getattr(el, "Representation", None)
        if rep is None:
            continue
        reps = rep.Representations if rep.Representations else []
        if len(reps) > 1:
            id_groups = defaultdict(list)
            for r in reps:
                rid = r.RepresentationIdentifier
                id_groups[rid].append(r)
            for rid, group in id_groups.items():
                if len(group) > 1:
                    findings.append(Finding(
                        level="8.2", code="DUP_REP_CONTEXT", severity="WARNING",
                        message=f"Element has {len(group)} '{rid}' representations",
                        elements=[_el_tuple(el)],
                        detail={"representation_id": rid,
                                "types": [r.RepresentationType for r in group]},
                    ))

    # 8.1 findings (from rep_fp_map built above)
    for (ifc_type, rfp), elems in rep_fp_map.items():
        if len(elems) > 1:
            findings.append(Finding(
                level="8.1", code="DUP_GEOMETRY", severity="INFO",
                message=f"{len(elems)} {ifc_type} elements share identical geometry ({rfp})",
                elements=[_el_tuple(e) for e in elems],
            ))

    # 8.3 Duplicate representation maps
    # two or more DISTINCT IfcRepresentationMap entities
    # with identical content.  Several IfcMappedItem pointing at one map is
    # correct reuse and is not reported.  Content is hashed at full depth.
    memo = ctx.__dict__.setdefault("_content_memo", {})
    map_groups = defaultdict(list)
    for m in ifc.by_type("IfcRepresentationMap"):
        try:
            map_groups[_content_hash(m, memo)].append(m)
        except Exception as exc:
            logger.debug("Suppressed exception: %s", exc)
    for fp, maps in map_groups.items():
        if len(maps) > 1:
            users = sum(len(getattr(m, "MapUsage", None) or []) for m in maps)
            findings.append(Finding(
                level="8.3", code="DUP_MAPPED_ITEM", severity="INFO",
                message=f"{len(maps)} IfcRepresentationMap entities have identical content "
                        f"({users} mapped items use them; one map would do)",
                elements=[_el_tuple(m) for m in maps],
                detail={"fingerprint": fp, "maps": len(maps), "mapped_items": users},
            ))

    return findings


@register_check("L6", "Relationship duplication")
def check_L6_relationships(ctx):
    """6.1-6.4 Spatial containment, material, classification, group duplicates."""
    findings = []
    ifc = ctx.ifc

    # 7.1 Duplicate spatial containment
    el_spatial = defaultdict(list)
    for rel in ifc.by_type("IfcRelContainedInSpatialStructure"):
        for el in rel.RelatedElements:
            el_spatial[el.id()].append(rel.RelatingStructure)

    for eid, structs in el_spatial.items():
        if len(structs) > 1:
            el = ifc.by_id(eid)
            findings.append(Finding(
                level="7.1", code="DUP_SPATIAL_CONTAINMENT", severity="WARNING",
                message=f"Element contained in {len(structs)} spatial structures",
                elements=[_el_tuple(el)],
                detail={"structures": [(s.id(), s.is_a(), getattr(s, "Name", "?")) for s in structs]},
            ))

    # 7.2 Duplicate material associations
    el_mats = defaultdict(list)
    for rel in ifc.by_type("IfcRelAssociatesMaterial"):
        mat = rel.RelatingMaterial
        mat_name = getattr(mat, "Name", None) or mat.is_a()
        for el in _rel_children(rel):
            el_mats[el.id()].append((rel.id(), mat_name, mat.id()))

    for eid, mats in el_mats.items():
        if len(mats) > 1:
            el = ifc.by_id(eid)
            mat_names = [m[1] for m in mats]
            findings.append(Finding(
                level="7.2", code="DUP_MATERIAL_ASSOC", severity="WARNING",
                message=f"Element has {len(mats)} material associations: {mat_names}",
                elements=[_el_tuple(el)],
                detail={"materials": mats},
            ))

    # 7.3 Duplicate classification references
    el_class = defaultdict(list)
    for rel in ifc.by_type("IfcRelAssociatesClassification"):
        ref = rel.RelatingClassification
        # links from IfcProject (or other contexts) to an IfcClassification
        # declare the systems in use; only references on objects are counted.
        if ref is None or not ref.is_a("IfcClassificationReference"):
            continue
        ref_id = getattr(ref, "Identification", None) or getattr(ref, "ItemReference", None) or "?"
        ref_name = getattr(ref, "Name", None) or "?"
        system = _classification_system(ref)
        for el in _rel_children(rel):
            if not (el.is_a("IfcProduct") or el.is_a("IfcTypeObject")):
                continue
            el_class[el.id()].append((rel.id(), ref_id, ref_name, system))

    # only the SAME reference (same system, same
    # identification) associated more than once is duplication; references
    # from different systems or different tables are legitimate.
    for eid, entries in list(el_class.items()):
        keyed = defaultdict(list)
        for rel_id, ref_id, ref_name, system in entries:
            keyed[(system, ref_id)].append((rel_id, ref_id, ref_name))
        el_class[eid] = [x for v in keyed.values() if len(v) > 1 for x in v]

    for eid, classes in el_class.items():
        if len(classes) > 1:
            el = ifc.by_id(eid)
            findings.append(Finding(
                level="7.3", code="DUP_CLASSIFICATION", severity="WARNING",
                message=f"Element has {len(classes)} classification references",
                elements=[_el_tuple(el)],
                detail={"classifications": classes},
            ))

    # 7.4 Duplicate group/zone assignments
    el_groups = defaultdict(list)
    for rel in ifc.by_type("IfcRelAssignsToGroup"):
        group = rel.RelatingGroup
        for el in _rel_children(rel):
            el_groups[(el.id(), group.id())].append(rel.id())

    for (eid, gid), rels in el_groups.items():
        if len(rels) > 1:
            el = ifc.by_id(eid)
            group = ifc.by_id(gid)
            findings.append(Finding(
                level="7.4", code="DUP_GROUP_ASSIGN", severity="WARNING",
                message=f"Element assigned to group '{getattr(group, 'Name', '?')}' via {len(rels)} relationships",
                elements=[_el_tuple(el)],
            ))

    return findings


@register_check("L7", "Spatial hierarchy")
def check_L7_hierarchy(ctx):
    """7.1-7.5 Duplicate storeys/buildings, aggregation, parallel decomposition, placement redundancy."""
    findings = []
    ifc = ctx.ifc

    # 3.8 Duplicate spatial elements
    # storeys are compared within their building and
    # buildings within their site.
    def _parent_id(obj):
        for rel in getattr(obj, "Decomposes", None) or []:
            if getattr(rel, "RelatingObject", None) is not None:
                return rel.RelatingObject.id()
        return None
    storeys = ifc.by_type("IfcBuildingStorey")
    elev_map = defaultdict(list)
    for s in storeys:
        elev = getattr(s, "Elevation", None)
        origin = ctx.get_origin(s)
        # compare in millimetres (origin is already in mm)
        elev_key = (round(elev * ctx.mm_per_unit, 0) if elev is not None
                    else (round(origin[2], 0) if origin else None))
        if elev_key is not None:
            elev_map[(_parent_id(s), elev_key)].append(s)
    for (_, elev), ss in elev_map.items():
        if len(ss) > 1:
            findings.append(Finding(
                level="3.8", code="DUP_STOREY", severity="WARNING",
                message=f"{len(ss)} storeys at elevation ~{elev}mm",
                elements=[_el_tuple(s) for s in ss],
            ))

    buildings = ifc.by_type("IfcBuilding")
    bldg_names = defaultdict(list)
    for b in buildings:
        name = getattr(b, "Name", None) or ""
        if name:
            bldg_names[(_parent_id(b), name.strip().lower())].append(b)
    for (_, name), bs in bldg_names.items():
        if len(bs) > 1:
            findings.append(Finding(
                level="3.8", code="DUP_BUILDING", severity="WARNING",
                message=f"{len(bs)} buildings named '{name}'",
                elements=[_el_tuple(b) for b in bs],
            ))

    # 7.5 Duplicate aggregation + 7.3 Parallel decomposition paths
    # (single pass over IfcRelAggregates for both checks)
    agg_pairs = defaultdict(int)
    aggregated_ids = set()
    for rel in ifc.by_type("IfcRelAggregates"):
        parent = rel.RelatingObject
        if parent is None:
            continue
        for child in _rel_children(rel):
            agg_pairs[(parent.id(), child.id())] += 1
            aggregated_ids.add(child.id())

    for (pid, cid), count in agg_pairs.items():
        if count > 1:
            parent = ifc.by_id(pid)
            child = ifc.by_id(cid)
            findings.append(Finding(
                level="7.5", code="DUP_AGGREGATION", severity="WARNING",
                message=f"Element aggregated into '{getattr(parent, 'Name', '?')}' {count} times",
                elements=[_el_tuple(child)],
            ))

    # 7.6 Parallel decomposition paths
    contained_ids = set()
    for rel in ifc.by_type("IfcRelContainedInSpatialStructure"):
        for el in rel.RelatedElements:
            contained_ids.add(el.id())

    parallel = aggregated_ids & contained_ids
    for eid in parallel:
        el = ifc.by_id(eid)
        findings.append(Finding(
            level="7.6", code="PARALLEL_DECOMPOSITION", severity="INFO",
            message=f"Element is both aggregated AND spatially contained",
            elements=[_el_tuple(el)],
        ))

    # Decision D-01: 8.4 does not apply to IFC2X3,
    # where IfcObjectPlacement.PlacesObject is SET [1:1]: every product must
    # have its own placement, so coinciding placements are required there.
    if (ifc.schema or "").upper().startswith("IFC2X3"):
        return findings

    # 8.4 Duplicate placements (decision D-08)
    #     Distinct IfcLocalPlacement entities with the SAME parent placement
    #     (PlacementRelTo) and the SAME relative transform: they could be merged
    #     into one without changing any placement relationship.  Placements
    #     relative to different parents are required by IFC's placement rules
    #     (a port relative to its own element, a door relative to its opening,
    #     an opening relative to its wall, a part relative to its assembly,
    #     a storey relative to its building) and are not compared.
    def _rel_key(lp):
        rel = getattr(lp, "RelativePlacement", None)
        if rel is None:
            return None
        loc = getattr(rel, "Location", None)
        coords = tuple(loc.Coordinates) if loc is not None else (0.0, 0.0, 0.0)
        coords = tuple(coords) + (0.0,) * (3 - len(coords))
        axis = getattr(rel, "Axis", None)
        ref = getattr(rel, "RefDirection", None)
        return (tuple(round(float(v) * ctx.mm_per_unit, 1) + 0.0 for v in coords),
                _unit_dir(axis.DirectionRatios) if axis is not None else (0.0, 0.0, 1.0),
                _unit_dir(ref.DirectionRatios) if ref is not None else (1.0, 0.0, 0.0))

    placement_groups = defaultdict(list)  # (parent id, relative key) -> [(placement_id, element)]
    for el in ctx.products:
        op = getattr(el, "ObjectPlacement", None)
        if op is None or not op.is_a("IfcLocalPlacement"):
            continue
        try:
            key = _rel_key(op)
            if key is None:
                continue
            parent = getattr(op, "PlacementRelTo", None)
            placement_groups[(parent.id() if parent is not None else None, key)].append((op.id(), el))
        except Exception as exc:
            logger.debug("Suppressed exception: %s", exc)
            continue

    for (parent_id, _), entries in placement_groups.items():
        unique_placement_ids = set(pid for pid, _ in entries)
        if len(unique_placement_ids) > 1:
            findings.append(Finding(
                level="8.4", code="DUP_PLACEMENT", severity="INFO",
                message=f"{len(unique_placement_ids)} distinct IfcLocalPlacement entities with the same "
                        f"parent placement and the same relative transform "
                        f"({len(entries)} elements; one placement would do)",
                elements=[_el_tuple(el) for _, el in entries],
                detail={"distinct_placements": len(unique_placement_ids),
                        "total_elements": len(entries),
                        "parent_placement": parent_id,
                        "placement_ids": sorted(unique_placement_ids)[:20]},
                resolution=_resolve("DUP_PLACEMENT"),
            ))

    return findings


@register_check("L9", "Schema-level redundancy")
def check_L9_schema(ctx):
    """9.1-9.2 Duplicate OwnerHistory and material sets."""
    findings = []
    ifc = ctx.ifc

    # 9.1 Duplicate IfcOwnerHistory instances
    oh_fp_map = defaultdict(list)
    for oh in ifc.by_type("IfcOwnerHistory"):
        try:
            payload = {}
            info = oh.get_info()
            for key, val in info.items():
                if key in ("id", "type"):
                    continue
                if hasattr(val, "get_info"):
                    payload[key] = _serialise_entity(val, max_depth=SERIALISE_DEPTH["owner_history"])
                else:
                    payload[key] = val
            fp = _hash_dict(payload)
            oh_fp_map[fp].append(oh)
        except Exception as exc:
            logger.debug("Suppressed exception: %s", exc)
            continue

    for fp, ohs in oh_fp_map.items():
        if len(ohs) > 1:
            findings.append(Finding(
                level="9.1", code="DUP_OWNER_HISTORY", severity="INFO",
                message=f"{len(ohs)} identical IfcOwnerHistory instances (could be consolidated to 1)",
                detail={"count": len(ohs), "fingerprint": fp,
                        "wasted_entities": len(ohs) - 1},
            ))

    # 9.2 Duplicate material layer/constituent sets
    for mat_type in ("IfcMaterialLayerSet", "IfcMaterialConstituentSet",
                     "IfcMaterialProfileSet"):
        mat_fp_map = defaultdict(list)
        try:
            mat_entities = ifc.by_type(mat_type)
        except Exception as exc:
            logger.debug("Suppressed exception: %s", exc)
            continue
        for mat in mat_entities:
            try:
                s = _serialise_entity(mat, max_depth=SERIALISE_DEPTH["material"])
                fp = _hash_dict(s) if s else None
                if fp:
                    mat_fp_map[fp].append(mat)
            except Exception as exc:
                logger.debug("Suppressed exception: %s", exc)
                continue
        for fp, mats in mat_fp_map.items():
            if len(mats) > 1:
                names = [getattr(m, "LayerSetName", None) or getattr(m, "Name", None) or "?" for m in mats]
                findings.append(Finding(
                    level="9.2", code="DUP_MATERIAL_SET", severity="INFO",
                    message=f"{len(mats)} identical {mat_type} definitions "
                            f"('{names[0]}') could be consolidated",
                    elements=[(_el_tuple(m) if hasattr(m, 'GlobalId') else
                               (m.id(), "N/A", names[idx], mat_type))
                              for idx, m in enumerate(mats)],
                    detail={"material_type": mat_type, "count": len(mats)},
                ))

    return findings


# ─── Analysis orchestrator ───────────────────────────────────────────────────

def _postprocess_findings(report):
    """Attach resolutions and compute impact scores for all findings.

    If the check function already set a composite severity (e.g.
    ``"CRITICAL-SCHEMA"``), it is left untouched.  If the check set a
    band-only severity (e.g. ``"WARNING"``), it is upgraded to a composite
    form using ``compose_severity`` so the original band is preserved but
    the dominant dimension tag is added from the scoring matrix.

    Impact scores are always computed if not already present.
    """
    for f in report.findings:
        if not f.resolution:
            f.resolution = RESOLUTIONS.get(f.code, "")

        # Build context for scoring
        context = {}
        if f.detail.get("qto_impact"):
            context["has_qto_impact"] = True
        if f.detail.get("property_conflicts"):
            context["has_property_conflicts"] = True
        if f.elements:
            context["element_count"] = len(f.elements)

        # Compute impact scores if not already set by the check function
        if not f.impact_scores:
            _, scores, priority = compute_severity(f.code, context)
            f.impact_scores = scores
            f.impact_scores["_priority"] = priority

        # Severity = "AUTO": the check defers entirely to the scoring matrix
        # for BOTH band and dimension (single source of truth).  Used by
        # checks whose band should not be hardcoded (e.g. 2.1/2.2/2.4/4.2).
        sev = f.severity
        if sev == "AUTO":
            composite, scores_auto, priority_auto = compute_severity(f.code, context)
            f.severity = composite
            if not f.impact_scores:
                f.impact_scores = scores_auto
                f.impact_scores["_priority"] = priority_auto
            continue

        # Upgrade band-only severities to composite form, preserving the
        # original band chosen by the check function.  Already-composite
        # severities (containing "-" in a non-INFO-LOW position) are kept.
        is_composite = (
            sev.startswith("INFO-LOW-") or
            ("-" in sev and not sev.startswith("INFO-LOW") and sev != sev.split("-")[0])
        )
        if not is_composite:
            # Band-only: use compose_severity to add the dimension tag
            # while keeping the check author's intended band.
            band = sev  # e.g. "CRITICAL", "WARNING", "INFO"
            composite, _, _ = compose_severity(band, f.code, context)
            f.severity = composite


def _read_header_metadata(ifc):
    """Return (schema, authoring_tool) from an open model's STEP header."""
    schema = getattr(ifc, "schema", "") or ""
    tool = ""
    try:
        fn = ifc.header.file_name
        parts = [str(fn.originating_system or "").strip(),
                 str(fn.preprocessor_version or "").strip()]
        tool = " / ".join(p for p in parts if p)
    except Exception as exc:
        logger.debug("Suppressed exception: %s", exc)
    return schema, tool


def describe_file(filepath: str) -> FileReport:
    """Open a file and record its metadata and size, without running checks."""
    report = FileReport(filepath=filepath, status="described")
    try:
        ifc = ifc_open(filepath)
    except Exception as e:
        report.errors.append(f"Failed to open: {e}")
        report.status = "failed"
        return report
    report.schema, report.authoring_tool = _read_header_metadata(ifc)
    report.total_entities = len(list(ifc))
    report.total_products = len(ifc.by_type("IfcProduct"))
    return report


def analyse_file(filepath: str, qto: bool = False) -> FileReport:
    report = FileReport(filepath=filepath, status="analysed")

    # File hash (1.1)
    try:
        with open(filepath, "rb") as fh:
            raw = fh.read()
            # hash from the DATA section on, so copies that differ only in
            # the header (export time stamp, author) count as the same file
            cut = raw.find(b"\nDATA;")
            report.file_hash = hashlib.sha256(raw[cut:] if cut >= 0 else raw).hexdigest()
    except Exception as exc:
        logger.debug("Suppressed exception: %s", exc)
        pass

    try:
        ifc = ifc_open(filepath)
    except Exception as e:
        report.errors.append(f"Failed to open: {e}")
        report.status = "failed"
        logger.warning("Failed to open %s: %s", filepath, e)
        return report

    report.ifc_model = ifc  # cache for cross-file checks
    report.schema, report.authoring_tool = _read_header_metadata(ifc)

    # Clear per-file serialisation caches
    _TYPE_SERIAL_CACHE.clear()
    _REP_BOX_CACHE.clear()
    _MATERIAL_SERIAL_CACHE.clear()
    _CONNECTED_IDS_CACHE.clear()

    all_entities = list(ifc)
    report.total_entities = len(all_entities)

    # Collect products
    seen_ids = set()
    products = []
    for st in PRODUCT_SUPERTYPES:
        for p in ifc.by_type(st):
            if p.id() not in seen_ids:
                seen_ids.add(p.id())
                products.append(p)
    report.total_products = len(products)

    # Compute adaptive thresholds
    mm_per_unit = _mm_per_unit(ifc)
    overlap_tolerances, overlap_global = compute_adaptive_overlap_tolerance(products, mm_per_unit)
    report.adaptive_thresholds = {
        "overlap_tolerances_mm": {k: round(v, 1) for k, v in overlap_tolerances.items()},
        "overlap_global_mm": round(overlap_global, 1),
    }
    logger.debug("Adaptive overlap: global=%.1fmm, %d per-type tolerances",
                 overlap_global, len(overlap_tolerances))

    # Precompute element-to-type and type-instance-count maps (used by L3 and L4)
    el_type_map = {}          # element_id -> type_entity_id
    el_type_entity = {}       # element_id -> type_entity (avoids ifc.by_id lookups)
    type_instance_count = defaultdict(int)  # type_id -> number of instances
    for rel in ifc.by_type("IfcRelDefinesByType"):
        try:
            type_obj = rel.RelatingType
            tid = type_obj.id()
            type_instance_count[tid] += len(rel.RelatedObjects)
            for obj in _rel_children(rel):
                el_type_map[obj.id()] = tid
                el_type_entity[obj.id()] = type_obj
        except Exception as exc:
            logger.debug("Suppressed exception: %s", exc)
            continue

    # Build shared context
    ctx = CheckContext(
        ifc=ifc, all_entities=all_entities, products=products,
        report=report,
        overlap_tolerances=overlap_tolerances, overlap_global=overlap_global,
        qto=qto,
    )
    ctx.mm_per_unit = mm_per_unit
    ctx.connected_ports = _connected_port_pairs(ifc)
    report.adaptive_thresholds["mm_per_unit"] = mm_per_unit
    ctx.el_type_map = el_type_map
    ctx.el_type_entity = el_type_entity
    ctx.type_instance_count = type_instance_count

    # Run registered checks in order
    import time
    for level, name, check_fn in _CHECK_REGISTRY:
        logger.debug("Running %s: %s", level, name)
        start_time = time.perf_counter()
        new_findings = check_fn(ctx)
        elapsed_ms = (time.perf_counter() - start_time) * 1000
        logger.debug("Check %s (%s) took %.2f ms", name, level, elapsed_ms)
        report.findings.extend(new_findings)
        ctx.prior_findings.extend(new_findings)

    # Placement failure summary
    unique_failures = {eid for eid, _ in ctx.placement_failures}
    report.placement_failures = len(unique_failures)
    if unique_failures and report.total_products > 0:
        pct = len(unique_failures) / report.total_products
        logger.debug("Placement extraction failed for %d/%d products (%.0f%%)",
                     len(unique_failures), report.total_products, pct * 100)
        if pct > 0.1:
            logger.warning("%.0f%% of products lack extractable placement — "
                           "spatial checks may be incomplete", pct * 100)
            report.errors.append(
                f"Placement extraction failed for {len(unique_failures)}/"
                f"{report.total_products} products ({pct:.0%}). "
                f"Overlap, proximity, and co-location checks may be incomplete."
            )

    # Post-processing: attach resolutions and compute severity scores
    _postprocess_findings(report)

    return report

# ─── Cross-file checks ───────────────────────────────────────────────────────

# ─── Precedence (docs/taxonomy.xlsx, sheet "Precedence") ──────────────────────────
# When one duplication raises several codes, the primary finding is kept and
# the findings it explains are marked "related" (not counted).  A finding D is
# linked to a primary P in two steps (decision D-03, option B):
#   1. every entity of D is in P            -> D is related to P;
#   2. otherwise remove from D the entities P's fix would remove: nothing
#      removed -> D unaffected; fewer than two left -> D related; else D is
#      split into a related part and a primary remainder.
# A primary keeps its own severity; the highest related severity is reported
# beside it (decision D-02, option A).  Rules are applied tier by tier.
_SHARED = ("SHARED_PSET", "SHARED_PSET_STRUCTURAL", "SHARED_PSET_ACCIDENTAL")
PRECEDENCE_RULES = [  # (rule, primary codes, related codes) — per-file rules, tier order
    ("PR-03", ("DUP_ELEMENT",), ("DUP_GEOMETRY", "DUP_PLACEMENT") + _SHARED),
    ("PR-04", ("DUP_ELEMENT",), ("OVERLAP_ELEMENT",)),
    ("PR-08", ("DUP_STOREY", "DUP_BUILDING"), ("DUP_PLACEMENT", "SEMANTIC_DUP", "SUPERSEDED_ELEMENT")),
    ("PR-06", ("SUPERSEDED_ELEMENT",), ("OVERLAP_ELEMENT", "SEMANTIC_DUP")),
    ("PR-05", ("SEMANTIC_DUP",), ("OVERLAP_ELEMENT",)),
    ("PR-07", ("REDUNDANT_PROXY",), ("MISCLASS_PROXY",)),
    ("PR-09", ("DUP_TYPE",), ("NEAR_DUP_TYPE",)),
    ("PR-10", ("DUP_TYPE",), ("SHARED_TYPE_PSET",)),
    ("PR-11", ("CONTRADICTORY_PROPS",), ("DUP_PSET_ON_ELEMENT",)),
]
_SEV_RANK = {"CRITICAL": 3, "WARNING": 2, "INFO": 1, "INFO-LOW": 0}


def _fix_removes(f):
    """Element ids that the primary finding's fix would remove ("Primary fix removes")."""
    ids = [e[0] for e in f.elements]
    if f.code in ("DUP_ELEMENT", "SEMANTIC_DUP", "DUP_STOREY", "DUP_BUILDING", "DUP_TYPE",
                  "DUP_PLACEMENT"):
        return set(sorted(ids)[1:])                      # all but one (lowest id kept)
    if f.code == "SUPERSEDED_ELEMENT":
        return {f.elements[0][0]} if f.elements else set()   # the older element
    if f.code == "REDUNDANT_PROXY":
        return {e[0] for e in f.elements if e[3] == "IfcBuildingElementProxy"}
    return set()                                          # e.g. 6.2 removes sets, not elements


def _sev_max(a, b):
    if not a:
        return b
    return a if _SEV_RANK.get(severity_band(a), -1) >= _SEV_RANK.get(severity_band(b), -1) else b


def _link(primary, d, rule, new_findings):
    """Apply the two-step linking of d to primary; return True if d changed."""
    p_ids = {e[0] for e in primary.elements}
    d_ids = [e[0] for e in d.elements]
    if not d_ids or not (set(d_ids) & p_ids):
        return False
    if set(d_ids) <= p_ids:
        d.role, d.related_to, d.rule = "related", primary.finding_id, rule
        primary.related.append(d.finding_id)
        primary.highest_related_severity = _sev_max(primary.highest_related_severity, d.severity)
        return True
    removed = set(d_ids) & _fix_removes(primary)
    if not removed:
        return False
    keep = [e for e in d.elements if e[0] not in removed]
    if len(keep) < 2:
        d.role, d.related_to, d.rule = "related", primary.finding_id, rule
        primary.related.append(d.finding_id)
        primary.highest_related_severity = _sev_max(primary.highest_related_severity, d.severity)
        return True
    part = Finding(level=d.level, code=d.code, severity=d.severity,
                   message=d.message + " [part explained by " + primary.finding_id + "]",
                   elements=[e for e in d.elements if e[0] in removed], detail=dict(d.detail),
                   resolution=d.resolution, impact_scores=dict(d.impact_scores),
                   finding_id=d.finding_id + "s", role="related", related_to=primary.finding_id, rule=rule)
    d.elements = keep
    d.detail = {**d.detail, "split_from_rule": rule}
    primary.related.append(part.finding_id)
    primary.highest_related_severity = _sev_max(primary.highest_related_severity, part.severity)
    new_findings.append(part)
    return True


def _assign_ids(findings, prefix):
    for i, f in enumerate(findings, 1):
        if not f.finding_id:
            f.finding_id = f"{prefix}{i}"


def apply_precedence(reports, cross_findings):
    """Mark related findings in every report and among the cross-file findings."""
    for k, r in enumerate(reports, 1):
        _assign_ids(r.findings, f"F{k}-")
        new = []
        for rule, prim_codes, rel_codes in PRECEDENCE_RULES:
            prims = [f for f in r.findings + new if f.code in prim_codes and f.role == "primary"]
            for d in [f for f in r.findings + new if f.code in rel_codes and f.role == "primary"]:
                for p in prims:
                    if p is not d and _link(p, d, rule, new) and d.role == "related":
                        break
        r.findings.extend(new)
    _assign_ids(cross_findings, "X-")
    # PR-01: a duplicate file explains the GlobalId conflicts and overlaps between the copies
    for p in [f for f in cross_findings if f.code == "DUP_FILE"]:
        dup_files = set(p.detail.get("files", []))
        for d in cross_findings:
            if d.role == "primary" and d.code in ("CROSS_FILE_GUID", "CROSS_DISCIPLINE_OVERLAP") \
                    and set(d.detail.get("files", [])) <= dup_files:
                d.role, d.related_to, d.rule = "related", p.finding_id, "PR-01"
                p.related.append(d.finding_id)
                p.highest_related_severity = _sev_max(p.highest_related_severity, d.severity)
    # PR-02: a GlobalId shared by one object exported twice explains its overlap
    for p in [f for f in cross_findings if f.code == "CROSS_FILE_GUID" and f.role == "primary"
              and f.detail.get("co_located")]:
        guids = {e[1] for e in p.elements}
        for d in cross_findings:
            if d.role == "primary" and d.code == "CROSS_DISCIPLINE_OVERLAP" \
                    and {e[1] for e in d.elements} <= guids:
                d.role, d.related_to, d.rule = "related", p.finding_id, "PR-02"
                p.related.append(d.finding_id)
                p.highest_related_severity = _sev_max(p.highest_related_severity, d.severity)
    # Transitivity: a finding related to a related finding belongs to the same root primary
    for pool in [r.findings for r in reports] + [cross_findings]:
        by_id = {f.finding_id: f for f in pool}
        for f in pool:
            seen = 0
            while f.role == "related" and by_id.get(f.related_to) is not None \
                    and by_id[f.related_to].role == "related" and seen < 20:
                f.related_to = by_id[f.related_to].related_to
                seen += 1


def _is_spatial_context(entity):
    """True for the spatial structure that the files of a federation share
    (decision D-07): project, site, building, storey and space, plus the
    relationships and property definitions that attach only to them."""
    try:
        if entity.is_a() in OVERLAP_SKIP_SPATIAL:
            return True
        def spatial(o):
            return o is not None and (o.is_a() in OVERLAP_SKIP_SPATIAL or o.is_a("IfcContext"))
        if entity.is_a("IfcRelAggregates"):
            return spatial(entity.RelatingObject)
        if entity.is_a("IfcRelContainedInSpatialStructure") or entity.is_a("IfcRelReferencedInSpatialStructure"):
            return spatial(entity.RelatingStructure)
        if entity.is_a("IfcRelDefinesByProperties") or entity.is_a("IfcRelAssociates"):
            objs = entity.RelatedObjects or ()
            return bool(objs) and all(spatial(o) for o in objs)
        if entity.is_a("IfcPropertySetDefinition"):
            rels = [r for r in entity.file.get_inverse(entity) if r.is_a("IfcRelDefinesByProperties")]
            return bool(rels) and all(spatial(o) for r in rels for o in (r.RelatedObjects or ()))
    except Exception as exc:
        logger.debug("Suppressed exception: %s", exc)
    return False


RESOLUTION_CROSS_FILE_GUID_COLOCATED = (
    "SEMI: The same object is exported in two files. Decide which model owns it "
    "and remove the copy from the other file; assigning new GlobalIds would leave "
    "the duplicate in place.")


def _same_object_across_files(entries, tol_m=0.05):
    """True when every entry is an IfcProduct of the same class and all world
    origins lie within tol_m metres of each other."""
    import ifcopenshell.util.placement as up
    import ifcopenshell.util.unit as uu
    classes, origins = set(), []
    for _, _, el, ifc in entries:
        if not el.is_a("IfcProduct") or getattr(el, "ObjectPlacement", None) is None:
            return False
        try:
            m = up.get_local_placement(el.ObjectPlacement)
            scale = uu.calculate_unit_scale(ifc)
            origins.append(tuple(float(m[i][3]) * scale for i in range(3)))
        except Exception:
            return False
        classes.add(el.is_a())
    if len(classes) != 1 or len(origins) < 2:
        return False
    return all(math.dist(origins[0], o) <= tol_m for o in origins[1:])


def cross_file_checks(reports: list[FileReport]) -> list[Finding]:
    """Checks that require comparing across multiple files."""
    findings = []

    # 2.2 Cross-file GUID duplicates
    guid_files = defaultdict(list)  # guid -> [(filepath, element_info)]
    for r in reports:
        ifc = r.ifc_model
        if ifc is None:
            continue
        try:
            for el in ifc:
                try:
                    guid = el.GlobalId
                    if guid:
                        guid_files[guid].append((os.path.basename(r.filepath), _el_tuple(el), el, ifc))
                except AttributeError:
                    continue
        except Exception as exc:
            logger.debug("Suppressed exception: %s", exc)
            continue

    for guid, entries in guid_files.items():
        files = set(e[0] for e in entries)
        if len(files) > 1 and all(_is_spatial_context(e[2]) for e in entries):
            continue   # decision D-07: shared spatial structure federates the files
        if len(files) > 1:
            # precedence PR-02: a shared GlobalId on co-located
            # objects of the same class is the same object exported in two
            # files. The fix is to keep it in the owning model and remove the
            # copy; new GlobalIds would leave the duplicate in place.
            co_located = _same_object_across_files(entries)
            findings.append(Finding(
                level="2.2", code="CROSS_FILE_GUID", severity="CRITICAL-SCHEMA",
                message=f"GUID {guid} appears in {len(files)} files: {sorted(files)}"
                        + (" (same class, same place: one object exported twice)" if co_located else ""),
                elements=[e[1] for e in entries],
                detail={"files": sorted(files), "co_located": co_located},
                resolution=(RESOLUTION_CROSS_FILE_GUID_COLOCATED if co_located else RESOLUTIONS.get("CROSS_FILE_GUID", "")),
            ))

    # 1.1 File-level duplicates (by hash)
    hash_files = defaultdict(list)
    for r in reports:
        if r.file_hash:
            hash_files[r.file_hash].append(os.path.basename(r.filepath))

    for h, files in hash_files.items():
        if len(files) > 1:
            findings.append(Finding(
                level="1.1", code="DUP_FILE", severity=compute_severity("DUP_FILE")[0],
                message=f"{len(files)} identical files (SHA-256 {h[:12]}…): {files}",
                detail={"hash": h, "files": files},
                impact_scores={**compute_severity("DUP_FILE")[1], "_priority": compute_severity("DUP_FILE")[2]},
            ))

    # 3.5 Cross-discipline element overlap
    #      Detects elements from different files that occupy the same location
    #      with the same or similar geometry but potentially conflicting properties.
    #      This is the classic "architect's wall vs structural wall" problem.
    if len(reports) > 1:
        # Collect (file, element_type, origin, rep_fingerprint, psets) per file
        file_elements = []  # [(filename, ifc_type, origin, rep_fp, element_tuple, psets)]
        for r in reports:
            ifc = r.ifc_model
            if ifc is None:
                continue
            try:
                fname = os.path.basename(r.filepath)
                mmpu = _mm_per_unit(ifc)        # compare files in millimetres
                _REP_BOX_CACHE.clear()          # representation ids are per file
                for p in ifc.by_type("IfcProduct"):
                    # as 3.2: spatial structure (site, building, storey, space)
                    # is shared by every file of a federation; it is not an overlap
                    if p.is_a() in OVERLAP_SKIP_SPATIAL:
                        continue
                    if p.is_a("IfcPort"):
                        continue   # as D-06: ports meeting across files are the interface between models
                    # as 3.2 (D-10, D-11): position and size of the geometry's
                    # bounding box in world coordinates; placement origin without geometry
                    box = _geometry_box_mm(p)
                    if box is not None:
                        origin, size = box
                    else:
                        origin = _get_placement_origin(p)
                        if origin is None:
                            continue
                        origin, size = tuple(c * mmpu for c in origin), None
                        if _origin_is_zero(origin):
                            continue   # objects placed at the model origin carry no location
                    rep_fp = fingerprint_representation(p)
                    psets = _get_psets_safe(p)
                    file_elements.append((fname, p.is_a(), origin, rep_fp, _el_tuple(p), psets, size))
                _REP_BOX_CACHE.clear()
            except Exception as exc:
                logger.debug("Suppressed exception: %s", exc)
                continue

        # neighbouring pairs within the tolerance (no fixed 100 mm cells)
        grid_x = build_spatial_grid(file_elements, FALLBACK_OVERLAP_TOLERANCE_MM, origin_fn=lambda e: e[2])
        for entry_a, entry_b in iter_grid_pairs(grid_x):
            if True:
                fa, type_a, orig_a, rfp_a, el_a, psets_a, size_a = entry_a
                fb, type_b, orig_b, rfp_b, el_b, psets_b, size_b = entry_b
                if fa == fb:
                    continue
                if size_a is not None and size_b is not None and not all(
                        abs(x - y) <= max(FALLBACK_OVERLAP_TOLERANCE_MM, 0.10 * max(x, y))
                        for x, y in zip(size_a, size_b)):
                    continue   # D-11: different sizes, not the same element
                # Check if same general category (both walls, both slabs, etc.)
                base_a = type_a.replace("StandardCase", "").replace("ElementedCase", "")
                base_b = type_b.replace("StandardCase", "").replace("ElementedCase", "")
                if base_a != base_b:
                    continue
                # Check actual distance
                dist = math.sqrt(sum((a - b) ** 2 for a, b in zip(orig_a, orig_b)))
                if dist > FALLBACK_OVERLAP_TOLERANCE_MM:
                    continue
                # Same type, same location, different files — check for property conflicts
                common_psets = set(psets_a.keys()) & set(psets_b.keys())
                conflicts = {}
                for pname in common_psets:
                    pa, pb = psets_a[pname], psets_b[pname]
                    common_props = set(pa.keys()) & set(pb.keys())
                    for prop in common_props:
                        if prop == "id":
                            continue
                        if pa[prop] != pb[prop]:
                            conflicts.setdefault(pname, {})[prop] = (
                                str(pa[prop])[:50], str(pb[prop])[:50])

                severity = "WARNING-INTEROP" if conflicts else "INFO-INTEROP"
                msg = (f"Cross-discipline overlap: {type_a} in '{fa}' and '{fb}' "
                       f"at same location (dist={dist:.1f}mm)")
                if conflicts:
                    n_conflicts = sum(len(v) for v in conflicts.values())
                    msg += f" with {n_conflicts} property conflict(s)"

                findings.append(Finding(
                    level="3.5", code="CROSS_DISCIPLINE_OVERLAP", severity=severity,
                    message=msg,
                    elements=[el_a, el_b],
                    detail={"files": [fa, fb], "distance_mm": round(dist, 1),
                            "property_conflicts": conflicts if conflicts else None},
                ))

    return findings


# ─── Reporting ────────────────────────────────────────────────────────────────

SEVERITY_ICON = {"CRITICAL": "🔴", "WARNING": "🟡", "INFO": "🔵", "INFO-LOW": "⚪"}

def _sev_icon(composite):
    """Get icon for a composite severity like 'CRITICAL-SCHEMA'."""
    band = severity_band(composite)
    return SEVERITY_ICON.get(band, "⚪")
LEVEL_NAMES = {
    "1.1": 'Duplicate file',
    "2.1": 'Duplicate GlobalId',
    "2.2": 'Cross-file GUID conflict',
    "3.1": 'Identical elements',
    "3.2": 'Overlapping elements',
    "3.3": 'Redundant proxy',
    "3.4": 'Semantic duplicate',
    "3.5": 'Cross-discipline overlap',
    "3.6": 'Superseded element',
    "3.7": 'Phase conflict',
    "3.8": 'Duplicate spatial element',
    "4.1": 'Misclassified proxy',
    "4.2": 'High proxy ratio',
    "5.1": 'Identical type definitions',
    "5.2": 'Near-duplicate types',
    "5.3": 'Orphaned type',
    "6.1": 'Duplicate pset on element',
    "6.2": 'Contradictory properties',
    "6.3": 'Shared identical pset',
    "6.4": 'Duplicate quantity set',
    "6.5": 'Property synonym / unit conflict',
    "6.6": 'Redundant instance pset',
    "6.7": 'Identical type pset',
    "7.1": 'Duplicate spatial containment',
    "7.2": 'Duplicate material association',
    "7.3": 'Duplicate classification',
    "7.4": 'Duplicate group assignment',
    "7.5": 'Duplicate aggregation',
    "7.6": 'Parallel decomposition path',
    "8.1": 'Identical geometry',
    "8.2": 'Redundant representation',
    "8.3": 'Duplicate representation map',
    "8.4": 'Duplicate placement',
    "9.1": 'Duplicate OwnerHistory',
    "9.2": 'Duplicate material set',
}

# ─── Taxonomy meta-structure ──────────────────────────────────
# Levels follow the IFC schema, ordered in five tiers (used for precedence):
#   T0  L1 Exchange file          — ISO 10303-21 file, outside the schema
#   T1  L2 Entity identity        — IfcRoot GlobalId
#   T2  L3 Occurrences            — IfcProduct: elements and spatial structure
#       L4 Occurrence classification — class choice of IfcProduct (proxies)
#       L5 Type definitions       — IfcTypeObject
#   T3  L6 Property definitions   — IfcPropertyDefinition
#       L7 Relationships          — IfcRelationship
#   T4  L8 Representation/placement — IfcRepresentation, IfcObjectPlacement
#       L9 Other resources        — IfcOwnerHistory, material definitions
TAXONOMY_DOMAINS = {
    "L1":  ("FILE", "Exchange file (ISO 10303-21 file, outside the schema)"),
    "L2":  ("IDENTITY", "Entity identity (IfcRoot (GlobalId))"),
    "L3":  ("OCCURRENCE", "Occurrences (IfcProduct: elements and spatial structure)"),
    "L4":  ("OCCURRENCE_CLASS", "Occurrence classification (IfcProduct class choice (proxies))"),
    "L5":  ("TYPE", "Type definitions (IfcTypeObject)"),
    "L6":  ("PROPERTY", "Property definitions (IfcPropertyDefinition)"),
    "L7":  ("RELATIONSHIP", "Relationships (IfcRelationship)"),
    "L8":  ("REPRESENTATION", "Representation and placement (IfcRepresentation, IfcObjectPlacement (resources))"),
    "L9":  ("RESOURCE", "Other resources (IfcOwnerHistory, material definitions (resources))"),
}

DOMAIN_LABELS = {
    "FILE": "Exchange file (L1)",
    "IDENTITY": "Entity identity (L2)",
    "OCCURRENCE": "Occurrences (L3)",
    "OCCURRENCE_CLASS": "Occurrence classification (L4)",
    "TYPE": "Type definitions (L5)",
    "PROPERTY": "Property definitions (L6)",
    "RELATIONSHIP": "Relationships (L7)",
    "REPRESENTATION": "Representation and placement (L8)",
    "RESOURCE": "Other resources (L9)",
}

# Analytical scope grouping for higher-level reporting
SCOPE_GROUPS = {
    "Duplication taxonomy (L1–L9)": [
        "FILE", "IDENTITY", "OCCURRENCE", "OCCURRENCE_CLASS", "TYPE", "PROPERTY", "RELATIONSHIP", "REPRESENTATION", "RESOURCE",
    ],
}

LEVEL_SCOPE = {
    "1.1": 'CROSS_FILE',
    "2.1": 'PER_FILE',
    "2.2": 'CROSS_FILE',
    "3.1": 'PER_FILE',
    "3.2": 'PER_FILE',
    "3.3": 'PER_FILE',
    "3.4": 'PER_FILE',
    "3.5": 'CROSS_FILE',
    "3.6": 'PER_FILE',
    "3.7": 'PER_FILE',
    "3.8": 'PER_FILE',
    "4.1": 'PER_FILE',
    "4.2": 'PER_FILE',
    "5.1": 'PER_FILE',
    "5.2": 'PER_FILE',
    "5.3": 'PER_FILE',
    "6.1": 'PER_FILE',
    "6.2": 'PER_FILE',
    "6.3": 'PER_FILE',
    "6.4": 'PER_FILE',
    "6.5": 'PER_FILE',
    "6.6": 'PER_FILE',
    "6.7": 'PER_FILE',
    "7.1": 'PER_FILE',
    "7.2": 'PER_FILE',
    "7.3": 'PER_FILE',
    "7.4": 'PER_FILE',
    "7.5": 'PER_FILE',
    "7.6": 'PER_FILE',
    "8.1": 'PER_FILE',
    "8.2": 'PER_FILE',
    "8.3": 'PER_FILE',
    "8.4": 'PER_FILE',
    "9.1": 'PER_FILE',
    "9.2": 'PER_FILE',
}


def print_report(report: FileReport, verbose: bool = False):
    fname = os.path.basename(report.filepath)
    print(f"\n{'='*76}")
    print(f"  {fname}")
    print(f"{'='*76}")
    print(f"  Entities: {report.total_entities}  |  Products: {report.total_products}")
    meta = [f"Schema: {report.schema or '?'}", f"Tool: {report.authoring_tool or '?'}"]
    if report.file_size_mb is not None:
        meta.append(f"Size: {report.file_size_mb:.2f} MB")
    if report.elapsed_s is not None:
        meta.append(f"Time: {report.elapsed_s:.1f} s")
    print(f"  {'  |  '.join(meta)}")
    at = report.adaptive_thresholds
    if at:
        parts = []
        og = at.get("overlap_global_mm")
        if og:
            parts.append(f"overlap={og}mm")
        ng = at.get("name_global_threshold")
        if ng:
            parts.append(f"name={ng:.3f}")
        tg = at.get("temporal_gap_days")
        if tg:
            parts.append(f"temporal={tg:.0f}d")
        elif at.get("unique_timestamps", 0) <= 1:
            parts.append("temporal=N/A")
        if parts:
            print(f"  Adaptive thresholds: {' | '.join(parts)}")

    if report.errors:
        print(f"\n  ⚠  Errors ({len(report.errors)}):")
        for e in report.errors[:5]:
            print(f"     • {e}")

    if not report.findings:
        print(f"\n  ✅ No duplication issues found")
        return

    # Group findings by level
    by_level = defaultdict(list)
    n_related = defaultdict(int)
    for f in report.findings:
        if f.role == "related":
            n_related[f.level] += 1     # explained by another finding; listed in the CSV
            continue
        by_level[f.level].append(f)

    for level in sorted(by_level.keys()):
        findings = by_level[level]
        icon = _sev_icon(findings[0].severity)
        level_name = LEVEL_NAMES.get(level, level)
        sev = findings[0].severity

        # Count total affected elements
        n_findings = len(findings)
        n_elements = sum(len(f.elements) for f in findings)

        rel = f" (+{n_related[level]} related)" if n_related.get(level) else ""
        print(f"\n  {icon} [{level}] {level_name}  —  {n_findings} finding(s){rel}, "
              f"{n_elements} element(s)  [{sev}]")

        shown = findings[:15] if verbose else findings[:5]
        for f in shown:
            print(f"     {f.message}")
            if verbose and f.elements:
                for eid, guid, name, etype in f.elements[:5]:
                    print(f"       #{eid} {etype} {guid} \"{name}\"")
                if len(f.elements) > 5:
                    print(f"       ... +{len(f.elements)-5} more")
            if verbose and f.detail:
                for k, v in f.detail.items():
                    if k not in ("fingerprint",):
                        print(f"       {k}: {v}")
            if verbose and f.resolution:
                print(f"       ⮕ {f.resolution}")
            if verbose and f.impact_scores:
                scores_str = " | ".join(f"{k}={v}" for k, v in f.impact_scores.items()
                                        if v > 0 and k != "_priority")
                priority = f.impact_scores.get("_priority", 0)
                if scores_str:
                    print(f"       📊 Impact: {scores_str} (priority: {priority})")

        if len(findings) > len(shown):
            print(f"     ... +{len(findings) - len(shown)} more findings")

    print()


def print_summary(reports: list[FileReport], cross_findings: list[Finding]):
    total_files = len(reports)

    all_findings = []
    for r in reports:
        all_findings.extend(r.findings)
    all_findings.extend(cross_findings)
    n_related_total = sum(1 for f in all_findings if f.role == "related")
    all_findings = [f for f in all_findings if f.role != "related"]   # count root causes only
    total_findings = len(all_findings)

    by_level = defaultdict(int)
    by_severity = defaultdict(int)
    by_code = defaultdict(int)
    for f in all_findings:
        by_level[f.level] += 1
        by_severity[f.severity] += 1
        by_code[f.code] += 1

    print(f"\n{'='*76}")
    print(f"  SUMMARY — {total_files} file(s), {total_findings} finding(s)"
          + (f" (+{n_related_total} related, explained by these)" if n_related_total else ""))
    print(f"{'='*76}")

    # ── Severity breakdown ──
    # Group by band first, then by composite severity within each band
    by_band = defaultdict(int)
    by_composite = defaultdict(int)
    for f in all_findings:
        band = severity_band(f.severity)
        by_band[band] += 1
        by_composite[f.severity] += 1

    print(f"\n  Severity breakdown:")
    for band in ("CRITICAL", "WARNING", "INFO", "INFO-LOW"):
        count = by_band.get(band, 0)
        if count == 0:
            continue
        icon = SEVERITY_ICON.get(band, "⚪")
        print(f"    {icon} {band}: {count}")
        # Show composite breakdown within this band
        composites = sorted(
            [(cs, n) for cs, n in by_composite.items() if severity_band(cs) == band],
            key=lambda x: -x[1]
        )
        for cs, n in composites:
            dim = severity_dimension(cs)
            print(f"       └ {cs}: {n} ({dim.lower()} driven)")

    # ── By domain and check ──
    if by_level:
        # Group levels by domain
        domain_findings = defaultdict(lambda: defaultdict(int))
        domain_totals = defaultdict(int)
        for level, count in by_level.items():
            level_prefix = "L" + level.split(".")[0]
            domain, _ = TAXONOMY_DOMAINS.get(level_prefix, ("UNKNOWN", ""))
            domain_findings[domain][level] = count
            domain_totals[domain] += count

        print(f"\n  By taxonomy domain:")
        for scope_label, scope_domains in SCOPE_GROUPS.items():
            # Check if any findings in this scope
            scope_total = sum(domain_totals.get(d, 0) for d in scope_domains)
            if scope_total == 0:
                continue
            print(f"\n    ┌─ {scope_label}: {scope_total} finding(s)")

            for domain in scope_domains:
                if domain not in domain_findings:
                    continue
                domain_label = DOMAIN_LABELS.get(domain, domain)
                dtotal = domain_totals[domain]
                # Only show domain header if scope has multiple domains
                if len([d for d in scope_domains if d in domain_findings]) > 1:
                    print(f"    ├─ {domain_label}: {dtotal}")

                levels_in_domain = sorted(domain_findings[domain].keys(),
                                           key=lambda x: [int(p) for p in x.split(".")])
                for level in levels_in_domain:
                    name = LEVEL_NAMES.get(level, level)
                    count = by_level[level]
                    scope = LEVEL_SCOPE.get(level, "?")
                    scope_tag = "🔗" if scope == "CROSS_FILE" else "📄"
                    # Severity distribution — group composites by band
                    level_composites = defaultdict(int)
                    for f in all_findings:
                        if f.level == level:
                            level_composites[f.severity] += 1
                    # Group by band for display
                    band_counts = defaultdict(list)
                    for cs, n in sorted(level_composites.items(), key=lambda x: -x[1]):
                        band = severity_band(cs)
                        band_counts[band].append((cs, n))
                    sev_parts = []
                    for band in ("CRITICAL", "WARNING", "INFO", "INFO-LOW"):
                        items = band_counts.get(band, [])
                        if not items:
                            continue
                        total_band = sum(n for _, n in items)
                        if len(items) == 1:
                            sev_parts.append(f"{total_band} {items[0][0]}")
                        else:
                            sev_parts.append(f"{total_band} {band}")
                    sev_str = ", ".join(sev_parts)
                    print(f"    │  {scope_tag} [{level}] {name}: {count} ({sev_str})")
            print(f"    └─")

    # ── Impact dimension heatmap ──
    dim_totals = {d: 0 for d in IMPACT_DIMENSION_NAMES}
    dim_max = {d: 0 for d in IMPACT_DIMENSION_NAMES}
    scored_count = 0
    for f in all_findings:
        if f.impact_scores:
            scored_count += 1
            for d in IMPACT_DIMENSION_NAMES:
                v = f.impact_scores.get(d, 0)
                dim_totals[d] += v
                dim_max[d] = max(dim_max[d], v)

    if scored_count > 0:
        print(f"\n  Impact dimension summary (across {scored_count} scored findings):")
        bar_chars = {0: "░", 1: "▒", 2: "▓", 3: "█"}
        for d in IMPACT_DIMENSION_NAMES:
            avg = dim_totals[d] / scored_count
            mx = dim_max[d]
            bar = bar_chars.get(mx, "█") * int(avg * 10 + 0.5)
            label = {"schema": "Schema violation",
                     "software": "Software failure",
                     "qto": "QTO / cost impact",
                     "interop": "Interoperability",
                     "bloat": "File bloat"}
            print(f"    {label.get(d, d):22s}  avg={avg:.2f}  max={mx}  {bar}")

    # ── QTO impact aggregation ──
    qto_totals = defaultdict(float)
    qto_finding_count = 0
    for f in all_findings:
        qto = f.detail.get("qto_impact", {}).get("estimated_double_counted", {})
        if qto:
            qto_finding_count += 1
            for key, val in qto.items():
                if isinstance(val, (int, float)):
                    qto_totals[key] += val

    if qto_totals:
        print(f"\n  Estimated QTO double-counting ({qto_finding_count} findings with quantities):")
        for key in sorted(qto_totals.keys()):
            val = qto_totals[key]
            # Detect likely unit from key name
            if "volume" in key.lower():
                converted = val / 1e9  # mm³ → m³
                print(f"    {key}: {converted:,.2f} m³")
            elif "area" in key.lower() or "surface" in key.lower():
                converted = val / 1e6  # mm² → m²
                print(f"    {key}: {converted:,.2f} m²")
            elif "length" in key.lower() or "perimeter" in key.lower():
                converted = val / 1e3  # mm → m
                print(f"    {key}: {converted:,.2f} m")
            else:
                print(f"    {key}: {val:,.2f}")

    # ── Resolution readiness ──
    auto_count = 0
    semi_count = 0
    manual_count = 0
    no_resolution = 0
    for f in all_findings:
        if f.resolution.startswith("AUTO"):
            auto_count += 1
        elif f.resolution.startswith("SEMI"):
            semi_count += 1
        elif f.resolution.startswith("MANUAL"):
            manual_count += 1
        else:
            no_resolution += 1

    actionable = auto_count + semi_count + manual_count
    if actionable > 0:
        print(f"\n  Resolution readiness:")
        print(f"    🟢 AUTO (tool can fix):        {auto_count:>6} ({auto_count/actionable:.0%})")
        print(f"    🟡 SEMI (needs confirmation):   {semi_count:>6} ({semi_count/actionable:.0%})")
        print(f"    🔴 MANUAL (human judgment):     {manual_count:>6} ({manual_count/actionable:.0%})")
        if no_resolution:
            print(f"    ⚪ Unclassified:                {no_resolution:>6}")

    # ── Adaptive thresholds used ──
    print(f"\n  Adaptive thresholds (per file):")
    for r in reports:
        fname = os.path.basename(r.filepath)
        at = r.adaptive_thresholds
        if not at:
            continue
        print(f"    {fname}:")

        # Overlap tolerances
        overlap_tols = at.get("overlap_tolerances_mm", {})
        overlap_global = at.get("overlap_global_mm")
        if overlap_tols:
            tol_items = sorted(overlap_tols.items(), key=lambda x: x[1])
            tol_range = f"{tol_items[0][1]}–{tol_items[-1][1]}" if len(tol_items) > 1 else f"{tol_items[0][1]}"
            print(f"      Overlap tolerance: {tol_range} mm across {len(overlap_tols)} types "
                  f"(global fallback: {overlap_global} mm)")
            # Show a few representative types
            shown = tol_items[:3] + (tol_items[-1:] if len(tol_items) > 3 else [])
            for ifc_type, tol in shown:
                short_type = ifc_type.replace("IfcWallStandardCase", "IfcWall*")
                print(f"        {short_type}: {tol} mm")
            if len(tol_items) > 4:
                print(f"        ... +{len(tol_items) - 4} more types")
        elif overlap_global:
            print(f"      Overlap tolerance: {overlap_global} mm (global, no per-type dimensions)")

        # Name thresholds
        name_thresholds = at.get("name_thresholds", {})
        name_global = at.get("name_global_threshold")
        if name_thresholds:
            nt_items = sorted(name_thresholds.items(), key=lambda x: x[1])
            nt_range = f"{nt_items[0][1]:.3f}–{nt_items[-1][1]:.3f}" if len(nt_items) > 1 else f"{nt_items[0][1]:.3f}"
            print(f"      Name similarity: {nt_range} across {len(name_thresholds)} schema types "
                  f"(global: {name_global:.3f})")
            for schema_type, thresh in nt_items[:3]:
                print(f"        {schema_type}: {thresh:.3f}")
            if len(nt_items) > 3:
                print(f"        ... +{len(nt_items) - 3} more types")
        elif name_global:
            print(f"      Name similarity: {name_global:.3f} (global fallback)")

        # Temporal gap
        temporal_gap = at.get("temporal_gap_days")
        unique_ts = at.get("unique_timestamps", 0)
        if temporal_gap:
            print(f"      Temporal gap: {temporal_gap:.0f} days "
                  f"(from {unique_ts} unique timestamps)")
        elif unique_ts <= 1:
            print(f"      Temporal gap: N/A (uniform timestamps — {unique_ts} unique)")

    print()


def _format_elements_for_csv(elements):
    """Compact element list into CSV-friendly columns.

    Returns (element_count, ifc_types, element_ids, global_ids, names)
    where list fields are semicolon-separated strings.
    """
    if not elements:
        return 0, "", "", "", ""
    count = len(elements)
    ifc_types = ";".join(dict.fromkeys(etype for _, _, _, etype in elements))
    eids = ";".join(str(eid) for eid, _, _, _ in elements)
    guids = ";".join(str(guid) for _, guid, _, _ in elements)
    names = ";".join(str(name or "") for _, _, name, _ in elements)
    return count, ifc_types, eids, guids, names


def files_csv_path(csv_path: str) -> str:
    """Companion path for the per-file CSV, e.g. results.csv -> results_files.csv."""
    base, ext = os.path.splitext(csv_path)
    return f"{base}_files{ext or '.csv'}"


def export_files_csv(reports: list[FileReport], skipped: list[tuple], csv_path: str):
    """Write one row per input file (analysed, described, failed or skipped)."""
    import datetime
    run_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        ios_version = ifcopenshell.version
    except Exception:
        ios_version = "?"
    rows = []
    for r in reports:
        rows.append({
            "file": os.path.basename(r.filepath), "status": r.status or "analysed",
            "schema": r.schema, "authoring_tool": r.authoring_tool,
            "file_size_mb": "" if r.file_size_mb is None else round(r.file_size_mb, 3),
            "entities": r.total_entities, "products": r.total_products,
            "findings": len(r.findings) if r.status == "analysed" else "",
            "elapsed_s": "" if r.elapsed_s is None else round(r.elapsed_s, 2),
            "placement_failures": r.placement_failures,
            "errors": " | ".join(r.errors),
        })
    for fpath, size_mb, reason in skipped:
        rows.append({
            "file": os.path.basename(fpath), "status": "skipped",
            "file_size_mb": "" if size_mb is None else round(size_mb, 3),
            "errors": reason,
        })
    fieldnames = ["file", "status", "schema", "authoring_tool", "file_size_mb",
                  "entities", "products", "findings", "elapsed_s",
                  "placement_failures", "errors",
                  "tool_version", "ifcopenshell_version", "seed", "run_utc"]
    for row in rows:
        row.update(tool_version=TOOL_VERSION, ifcopenshell_version=ios_version,
                   seed=RANDOM_SEED, run_utc=run_utc)
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, restval="")
        writer.writeheader()
        writer.writerows(rows)
    logger.info("Exported %d file rows to %s", len(rows), csv_path)


def export_csv(reports: list[FileReport], cross_findings: list[Finding], csv_path: str):
    rows = []
    for r in reports:
        fname = os.path.basename(r.filepath)
        for f in r.findings:
            count, ifc_types, eids, guids, names = _format_elements_for_csv(f.elements)
            rows.append({
                "file": fname, "level": f.level, "code": f.code,
                "severity": f.severity, "element_count": count,
                "ifc_types": ifc_types,
                "element_ids": eids, "global_ids": guids, "names": names,
                "message": f.message,
                "detail": json.dumps(f.detail) if f.detail else "",
                "resolution": f.resolution,
                "impact_scores": json.dumps(f.impact_scores) if f.impact_scores else "",
                "finding_id": f.finding_id, "role": f.role, "related_to": f.related_to, "rule": f.rule,
                "related_count": len(f.related), "highest_related_severity": f.highest_related_severity,
            })
    for f in cross_findings:
        count, ifc_types, eids, guids, names = _format_elements_for_csv(f.elements)
        rows.append({
            "file": "(cross-file)", "level": f.level, "code": f.code,
            "severity": f.severity, "element_count": count,
            "ifc_types": ifc_types,
            "element_ids": eids, "global_ids": guids, "names": names,
            "message": f.message,
            "detail": json.dumps(f.detail) if f.detail else "",
            "resolution": f.resolution,
            "impact_scores": json.dumps(f.impact_scores) if f.impact_scores else "",
            "finding_id": f.finding_id, "role": f.role, "related_to": f.related_to, "rule": f.rule,
            "related_count": len(f.related), "highest_related_severity": f.highest_related_severity,
        })

    if not rows:
        logger.info("No findings: writing a CSV with the header only.")

    fieldnames = ["file", "level", "code", "severity", "element_count",
                  "ifc_types", "element_ids", "global_ids", "names",
                  "message", "detail", "resolution", "impact_scores",
                  "finding_id", "role", "related_to", "rule", "related_count", "highest_related_severity"]
    # UTF-8 with BOM: property names in any language, and Excel opens it correctly
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    logger.info("Exported %d rows to %s", len(rows), csv_path)


def collect_ifc_files(path, recursive=False):
    p = Path(path)
    if p.is_file() and p.suffix.lower() == ".ifc":
        return [str(p)]
    if p.is_dir():
        pattern = "**/*.ifc" if recursive else "*.ifc"
        return sorted(str(f) for f in p.glob(pattern))
    raise FileNotFoundError(f"{path} is not an IFC file or directory.")


# ─── CLI ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="IFC Duplication Checker v3 — full taxonomy (L1–L9)",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    parser.add_argument("path", nargs="?", help="IFC file or directory")
    parser.add_argument("-r", "--recursive", action="store_true")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--csv", metavar="FILE", help="Export to CSV")
    parser.add_argument("--level", metavar="L", help="Filter to specific level (e.g. '2.1' or '3')")
    parser.add_argument("--severity", metavar="S", choices=["CRITICAL", "WARNING", "INFO", "INFO-LOW"],
                        help="Filter by minimum severity")
    parser.add_argument("--hide-low", action="store_true",
                        help="Hide INFO-LOW findings (Revit system psets, weak near-duplicates)")
    parser.add_argument("--debug", action="store_true",
                        help="Enable debug logging (threshold computations, fingerprint details)")
    parser.add_argument("--quiet", action="store_true",
                        help="Suppress progress output; only show reports and errors")
    parser.add_argument("-x", "--nocross", action="store_true",
                        help="Do not compute cross-file findings (in case files are not correlated or to speed up analysis)")
    parser.add_argument("--max-size-mb", type=float, default=None,
                        help="Skip analyzing files larger than this size in MB")
    parser.add_argument("--qto", action="store_true",
                        help="Compute QTO (quantity take-off) impact estimates for duplicate findings. "
                             "Off by default as it adds computation time.")
    parser.add_argument("--no-precedence", action="store_true",
                        help="Report every finding as primary (do not apply the precedence rules)")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED,
                        help=f"Seed for sampled statistics (default {DEFAULT_SEED})")
    parser.add_argument("--describe-only", action="store_true",
                        help="Record file metadata (schema, tool, size, entities, products) "
                             "without running checks. Use with --csv.")
    parser.add_argument("--output", metavar="FILE", help="Write all output (stdout) to this file with UTF-8 encoding (with BOM for Windows compatibility)")
    args = parser.parse_args()

    global RANDOM_SEED
    RANDOM_SEED = args.seed

    import sys
    import io
    if args.output:
        f = open(args.output, 'w', encoding='utf-8-sig')
        sys.stdout = f

    # Configure logging
    if args.debug:
        log_level = logging.DEBUG
    elif args.quiet:
        log_level = logging.WARNING
    else:
        log_level = logging.INFO
    logging.basicConfig(level=log_level, format="%(levelname)s: %(message)s")

    try:
        if args.path:
            ifc_files = collect_ifc_files(args.path, args.recursive)
        else:
            parser.print_help()
            sys.exit(1)
    except FileNotFoundError as e:
        logger.error("%s", e)
        sys.exit(1)

    if not ifc_files:
        logger.error("No IFC files found.")
        sys.exit(1)

    logger.info("Analysing %d IFC file(s)...", len(ifc_files))

    import time
    reports = []
    skipped = []   # (path, size_mb, reason)
    print(f"IfcReduce checker v{TOOL_VERSION}  |  IfcOpenShell {getattr(ifcopenshell, 'version', '?')}  |  seed {RANDOM_SEED}")
    for fpath in ifc_files:
        fname = os.path.basename(fpath)
        try:
            file_size = os.path.getsize(fpath)
            file_size_mb = file_size / (1024 * 1024)
        except Exception:
            file_size = None
            file_size_mb = None
        if args.max_size_mb is not None and file_size_mb is not None and file_size_mb > args.max_size_mb:
            reason = f"File size {file_size_mb:.2f} MB exceeds threshold of {args.max_size_mb:.2f} MB"
            logger.info("  ▸ skipped %s %s", fname, reason)
            print(f"\n  SKIPPED {fname}: {reason}")
            skipped.append((fpath, file_size_mb, reason))
            continue
        size = f" [{file_size_mb:.2f} MB]" if file_size_mb is not None else ""
        logger.info("  ▸ %s ...%s", fname, size)
        start_time = time.time()
        if args.describe_only:
            r = describe_file(fpath)
        else:
            r = analyse_file(fpath, qto=args.qto)
        elapsed = time.time() - start_time
        r.file_size_mb = file_size_mb
        r.elapsed_s = elapsed
        n = len(r.findings)
        crits = sum(1 for f in r.findings if severity_band(f.severity) == "CRITICAL")
        warns = sum(1 for f in r.findings if severity_band(f.severity) == "WARNING")
        status = f"{n} findings"
        if crits:
            status += f" ({crits} critical)"
        logger.info("    OK  [%s]\t%s\t(%.2fs)", status, size, elapsed)
        reports.append(r)

    if args.describe_only:
        for r in reports:
            print(f"  {os.path.basename(r.filepath)}  |  {r.status}  |  {r.schema or '?'}  |  "
                  f"{r.authoring_tool or '?'}  |  {r.total_entities} entities  |  {r.total_products} products")
        if args.csv:
            export_files_csv(reports, skipped, files_csv_path(args.csv))
        if args.output:
            sys.stdout.close()
        return

    # Cross-file checks
    cross_findings = []
    if len(reports) > 1 and not args.nocross:
        logger.info("  Running cross-file checks ...")
        cross_findings = cross_file_checks(reports)
        logger.info("    %d cross-file findings", len(cross_findings))

    if not args.no_precedence:
        apply_precedence(reports, cross_findings)

    # Apply filters
    sev_order = {"CRITICAL": 0, "WARNING": 1, "INFO": 2, "INFO-LOW": 3}
    for r in reports:
        if args.level:
            r.findings = [f for f in r.findings if f.level.startswith(args.level)]
        if args.severity:
            min_sev = sev_order[args.severity]
            r.findings = [f for f in r.findings if sev_order.get(severity_band(f.severity), 9) <= min_sev]
    if args.level:
        cross_findings = [f for f in cross_findings if f.level.startswith(args.level)]
    if args.severity:
        cross_findings = [f for f in cross_findings if sev_order.get(severity_band(f.severity), 9) <= sev_order[args.severity]]

    # Apply --hide-low filter
    if args.hide_low:
        for r in reports:
            r.findings = [f for f in r.findings if severity_band(f.severity) != "INFO-LOW"]
        cross_findings = [f for f in cross_findings if severity_band(f.severity) != "INFO-LOW"]

    # Print reports
    for r in reports:
        print_report(r, verbose=args.verbose)

    if cross_findings:
        print(f"\n{'='*76}")
        print(f"  CROSS-FILE FINDINGS")
        print(f"{'='*76}")
        for f in cross_findings:
            if f.role == "related":
                continue
            icon = _sev_icon(f.severity)
            rel = f"  (+{len(f.related)} related)" if f.related else ""
            print(f"  {icon} [{f.level}] {f.message}{rel}")

    if len(reports) > 1 or cross_findings:
        print_summary(reports, cross_findings)


    if args.csv:
        export_csv(reports, cross_findings, args.csv)
        export_files_csv(reports, skipped, files_csv_path(args.csv))

    # Close output file if redirected
    if args.output:
        sys.stdout.close()


if __name__ == "__main__":
    main()
