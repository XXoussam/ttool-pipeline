"""
ttool_exporter.py
-----------------
Extracts rich design + requirement context from a TTool project. Merges three
sources so the LLM sees as much of the model's actual semantics as possible:

  1. SysML V2 textual export (rich: timing, guards, transitions, connections)
     -> TTool/sysmlv2/coffeemachine.sysml when available
  2. UPPAAL pragmas embedded in the .ttool XML (formal properties: invariants,
     liveness, reachability) -> ground truth for what each requirement means
  3. AVATAR Requirements section in the .ttool XML (human-readable text)

Falls back to raw XML parsing for design if the SysML V2 file is absent.
"""

import os
import xml.etree.ElementTree as ET

# ── Paths ─────────────────────────────────────────────────────────────────────

TTOOL_ROOT     = r"C:\Users\saoud\OneDrive\Bureau\EURECOM\S2_PROJECT\TTool"
TTOOL_PROJECT  = "CoffeeMachine_Avatar.ttool"
SYSML_FILENAME = "coffeemachine.sysml"


def _build_paths():
    """Recompute design/requirements/sysml paths from TTOOL_PROJECT."""
    global DESIGN_XML, REQUIREMENTS_XML, SYSML_V2_PATH

    project_dir = os.path.join(TTOOL_ROOT, "modeling", TTOOL_PROJECT)
    # The .ttool folder usually contains an XML named like the folder
    # (minus the .ttool suffix). Fall back to the first .xml inside.
    xml_basename = TTOOL_PROJECT.replace(".ttool", "") + ".xml"
    xml_path = os.path.join(project_dir, xml_basename)
    if not os.path.isfile(xml_path) and os.path.isdir(project_dir):
        for f in os.listdir(project_dir):
            if f.lower().endswith(".xml"):
                xml_path = os.path.join(project_dir, f)
                break

    DESIGN_XML       = xml_path
    REQUIREMENTS_XML = xml_path
    SYSML_V2_PATH    = os.path.join(TTOOL_ROOT, "sysmlv2", SYSML_FILENAME)


def apply_project(repo_name: str, sysml: str | None = None):
    """Switch to a different .ttool project and rebuild path constants.

    repo_name : .ttool folder name under TTool/modeling/
    sysml     : optional SysML V2 filename under TTool/sysmlv2/. If omitted,
                derive from repo_name (lowercased, minus _Avatar / .ttool).
    """
    global TTOOL_PROJECT, SYSML_FILENAME
    TTOOL_PROJECT = repo_name
    if sysml:
        SYSML_FILENAME = sysml
    else:
        derived = (
            repo_name.replace(".ttool", "")
                     .replace("_Avatar", "")
                     .replace("_avatar", "")
                     .lower()
        )
        SYSML_FILENAME = f"{derived}.sysml"
    _build_paths()


_build_paths()


# ── 0a. SysML V2 textual export ──────────────────────────────────────────────

def load_sysml_v2(path: str | None = None) -> str:
    """Return the SysML V2 text file contents, or '' if missing."""
    if path is None:
        path = SYSML_V2_PATH
    if not os.path.isfile(path):
        return ""
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        content = f.read()
    print(f"[EXPORTER] SysML V2 loaded from {os.path.basename(path)}: {len(content)} chars")
    return content


# ── 0b. UPPAAL pragmas (formal properties) ───────────────────────────────────

def extract_uppaal_pragmas(xml_path: str | None = None) -> str:
    if xml_path is None:
        xml_path = DESIGN_XML
    """
    Pulls the UPPAAL pragma block from the .ttool XML. These are CTL / safety
    / liveness queries the designer attached to the model; they are the most
    precise statement of what each textual requirement means.
    """
    if not os.path.isfile(xml_path):
        return ""

    tree = ET.parse(xml_path)
    root = tree.getroot()

    lines = []
    # Preferred source: each pragma line is stored as its own <Line value="..."/>
    # element under the pragma's <extraparam>. XML attribute normalisation turns
    # the newlines in the <infoparam value="..."> form into spaces, so that one
    # is unusable.
    for comp in root.iter("COMPONENT"):
        info = comp.find("infoparam")
        if info is None:
            continue
        if info.get("name", "").strip().lower() != "uppaal pragma":
            continue
        extra = comp.find("extraparam")
        if extra is None:
            continue
        for child in extra.iter("Line"):
            val = (child.get("value", "") or "").strip()
            if val:
                lines.append(val)

    if not lines:
        return ""

    pragma_text = "\n".join(lines)
    print(f"[EXPORTER] UPPAAL pragmas extracted: {len(lines)} properties")
    return pragma_text


# ── 1. AVATAR Design → structured text ───────────────────────────────────────

def extract_avatar_design(xml_path: str | None = None) -> str:
    if xml_path is None:
        xml_path = DESIGN_XML
    """
    Parses the <Modeling type="AVATAR Design"> section and returns
    a structured text description of all blocks, attributes, signals,
    and state machine transitions — suitable as LLM context.
    """
    if not os.path.isfile(xml_path):
        raise FileNotFoundError(f"TTool XML not found: {xml_path}")

    tree = ET.parse(xml_path)
    root = tree.getroot()

    lines = []

    for modeling in root.findall("Modeling"):
        if "AVATAR Design" not in modeling.get("type", ""):
            continue

        tabs = modeling.get("tabs", "").split("$")
        lines.append(f"=== AVATAR Design ===")
        lines.append(f"Tabs: {', '.join(tabs)}\n")

        for panel in modeling:
            panel_name = panel.get("name", "")
            if not panel_name:
                continue
            lines.append(f"--- Block: {panel_name} ---")

            for comp in panel.findall("COMPONENT"):
                info  = comp.find("infoparam")
                extra = comp.find("extraparam")
                if info is None:
                    continue

                ctype = info.get("name", "")
                cname = info.get("value", "")

                # Attributes / methods
                if ctype in ("Attribute", "Method", "Signal"):
                    lines.append(f"  [{ctype}] {cname}")

                # State machine states
                elif "State" in ctype or "state" in ctype:
                    lines.append(f"  [State] {cname}")

                # Transitions
                elif "Transition" in ctype or "transition" in ctype:
                    guard = ""
                    action = ""
                    if extra is not None:
                        for child in extra:
                            if child.tag == "guard":
                                guard = child.get("data", "")
                            elif child.tag == "action":
                                action = child.get("data", "")
                    detail = f" [guard: {guard}]" if guard else ""
                    detail += f" [action: {action}]" if action else ""
                    lines.append(f"  [Transition] {cname}{detail}")

                # Generic components with extraparam data
                elif extra is not None:
                    for child in extra:
                        data = child.get("data", child.text or "")
                        if data and data.strip():
                            lines.append(f"  [{ctype}] {cname}: {data.strip()}")
                            break

            lines.append("")

    if not lines:
        return "(No AVATAR Design found in this XML.)"

    result = "\n".join(lines)
    print(f"[EXPORTER] Design extracted: {len(result)} chars")
    return result


# ── 2. AVATAR Requirements → structured text ─────────────────────────────────

def extract_avatar_requirements(xml_path: str | None = None) -> str:
    if xml_path is None:
        xml_path = REQUIREMENTS_XML
    """
    Parses the <Modeling type="Avatar Requirement"> section and returns
    a structured text of all requirement nodes.
    """
    if not os.path.isfile(xml_path):
        raise FileNotFoundError(f"TTool XML not found: {xml_path}")

    tree = ET.parse(xml_path)
    root = tree.getroot()

    lines = []

    for modeling in root.findall("Modeling"):
        m_type = modeling.get("type", "")
        if "Requirement" not in m_type and "requirement" not in m_type:
            continue

        tab_name = modeling.get("nameTab", m_type)
        lines.append(f"=== {tab_name} ===\n")

        for panel in modeling:
            panel_name = panel.get("name", "")
            if panel_name:
                lines.append(f"--- Panel: {panel_name} ---")

            for comp in panel.findall("COMPONENT"):
                info  = comp.find("infoparam")
                extra = comp.find("extraparam")
                if info is None:
                    continue

                comp_name = info.get("value", "")
                comp_type = info.get("name", "")
                lines.append(f"\n[{comp_type}] {comp_name}")

                if extra is not None:
                    for child in extra:
                        tag  = child.tag
                        data = child.get("data", child.text or "")
                        if data and data.strip():
                            lines.append(f"  {tag}: {data.strip()}")

    if not lines:
        return "(No Avatar Requirements found in this XML.)"

    result = "\n".join(lines)
    print(f"[EXPORTER] Requirements extracted: {len(result)} chars")
    return result


# ── 3. Convenience: load both at once ────────────────────────────────────────

def load_ttool_context(
    design_xml: str | None = None,
    requirements_xml: str | None = None,
    sysml_v2_path: str | None = None,
) -> dict:
    if design_xml is None:
        design_xml = DESIGN_XML
    if requirements_xml is None:
        requirements_xml = REQUIREMENTS_XML
    if sysml_v2_path is None:
        sysml_v2_path = SYSML_V2_PATH
    """
    Returns a dict with:
        'sysml_design'      : rich design context (SysML V2 if available,
                              otherwise XML-derived structured text),
                              appended with UPPAAL formal properties.
        'requirements_text' : AVATAR Requirements structured text
    """
    context = {}

    sysml_v2 = load_sysml_v2(sysml_v2_path)
    if sysml_v2:
        design_text = (
            "=== SysML V2 design (authoritative: includes timing, guards, "
            "transitions, connections) ===\n" + sysml_v2
        )
    else:
        try:
            design_text = extract_avatar_design(design_xml)
        except Exception as e:
            print(f"[EXPORTER] Warning - could not extract design: {e}")
            design_text = f"(design unavailable: {e})"

    pragmas = extract_uppaal_pragmas(design_xml)
    if pragmas:
        design_text += (
            "\n\n=== UPPAAL formal properties (authoritative semantics for each "
            "requirement) ===\n"
            "Notation: A[] P = always P;  E<> P = P is reachable;  "
            "E[] P = exists a path where always P;  "
            "F X --> Y = from X, Y is eventually reached.\n"
            + pragmas
        )

    context["sysml_design"] = design_text

    try:
        context["requirements_text"] = extract_avatar_requirements(requirements_xml)
    except Exception as e:
        print(f"[EXPORTER] Warning - could not extract requirements: {e}")
        context["requirements_text"] = f"(unavailable: {e})"

    return context


# ── Quick test ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    ctx = load_ttool_context()

    print("\n" + "=" * 60)
    print("AVATAR DESIGN (first 500 chars):")
    print(ctx["sysml_design"][:500])

    print("\n" + "=" * 60)
    print("AVATAR REQUIREMENTS (first 500 chars):")
    print(ctx["requirements_text"][:500])
