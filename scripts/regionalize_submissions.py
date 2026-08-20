"""
Restructure Member-and-Stakeholder-Submissions: states by UN region,
contractors separated, everything else separated again.

Luca: "If possible make folders separating states and then separate them by
UN regions and then also put all other contractors into a different folder
and then others into another folder."

    Member-and-Stakeholder-Submissions/
        States/{UN region}/{Country}/...
        Contractors/{Company}/...
        Other/{category}/{Entity}/...

EXPLICIT LOOKUP, NOT FUZZY RULES
----------------------------------
Every one of the 86 submitter folders is classified by hand below rather than
by pattern. The submitter-alias work earlier in this session found real
damage from pattern-based shortcuts: a substring match let the state "Nauru"
resolve into its own sponsored contractor, "Nauru Ocean Resources Inc." A
classification that decides whether an entity is a STATE, a COMPANY or
something else needs to be even more certain than a name-merging alias, so
this is a lookup table checked against the actual folder, not a guess from the
name's shape. BGR and DNV are the clearest reason why: both are named after a
country-adjacent abbreviation but are not the state itself - BGR is Germany's
sponsored contractor (a federal geoscience institute acting as one), DNV is an
independent Norwegian certification body with no exploration contract at all.

UN regional groups, the same five used across the UN system:
    African States, Asia-Pacific States, Eastern European States,
    Latin American and Caribbean States (GRULAC),
    Western European and Others Group (WEOG)

Usage:
    python scripts/regionalize_submissions.py --plan
    python scripts/regionalize_submissions.py --apply
"""

from __future__ import annotations

import argparse
import sqlite3
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"
PREFIX = "Member-and-Stakeholder-Submissions/"

AFRICAN = "African-States"
ASIA_PACIFIC = "Asia-Pacific-States"
EASTERN_EUROPE = "Eastern-European-States"
GRULAC = "Latin-American-and-Caribbean-States"
WEOG = "Western-European-and-Other-States"

# Submitter folder name -> UN region. A state, always.
STATES = {
    "Argentina": GRULAC, "Australia": WEOG, "Bangladesh": ASIA_PACIFIC,
    "Belgium": WEOG, "Brazil": GRULAC, "Canada": WEOG, "Chile": GRULAC,
    "China": ASIA_PACIFIC, "Costa-Rica": GRULAC, "Fiji": ASIA_PACIFIC,
    "Finland": WEOG, "France": WEOG, "Germany": WEOG, "India": ASIA_PACIFIC,
    "Indonesia": ASIA_PACIFIC, "Ireland": WEOG, "Italy": WEOG,
    "Jamaica": GRULAC, "Japan": ASIA_PACIFIC, "Mexico": GRULAC,
    "Micronesia": ASIA_PACIFIC, "Morocco": AFRICAN, "Myanmar": ASIA_PACIFIC,
    "Nauru": ASIA_PACIFIC, "Netherlands": WEOG, "New-Zealand": WEOG,
    "Norway": WEOG, "Philippines": ASIA_PACIFIC, "Poland": EASTERN_EUROPE,
    "Portugal": WEOG, "Republic-of-Korea": ASIA_PACIFIC,
    "Russia": EASTERN_EUROPE, "Singapore": ASIA_PACIFIC, "Spain": WEOG,
    "Trinidad-And-Tobago": GRULAC, "USA": WEOG, "United-Kingdom": WEOG,
    # A collective bloc statement of African member states, not one country,
    # but it is a STATES-level submission and belongs with them rather than
    # filed as an NGO or a company.
    "African-Group": AFRICAN,
}

# Companies holding, or associated with holding, an exploration contract -
# never a state, whatever their name suggests.
CONTRACTORS = {
    "BGR",                          # Germany's sponsored contractor, not the state
    "Beijing-Pioneer-Hi-tech-Dev-Corp-Ltd",
    "Center-For-Polar-And-Deep-Ocean-Developm",
    "Comra", "Deep-Ocean-Resources-Development-Co-Lt", "Impossible-Metals-Inc",
    "Interoceanmetal-Joint-Organization", "JOGMEC", "Marawa",
    "NORI", "Nauru-Ocean-Resources-Inc",   # NORI's joint filings with TOML/BMJL
    "New-Horizon-Mining", "Tonga-Offshore-Mining-Limited",
    "Uk-Seabed-Resources-Ltd",             # UKSRL, not the United Kingdom itself
}

# Everything else, with the sub-bucket a person would actually look under.
OTHER = {
    "Acad-mie-Africaine-De-La-Pratique-Du-Dro": "Academic-and-Research",
    "Advisory-Committee-on-Protection-of-the-": "ISA-Bodies-and-Working-Groups",
    "Chair-Of-The-Open-ended-Working-Group-Of": "ISA-Bodies-and-Working-Groups",
    "Co-facilitators-Of-The-Working-Group": "ISA-Bodies-and-Working-Groups",
    "Deep-Currents-Collective": "NGOs-and-Civil-Society",
    "Deep-Ocean-Stewardship-Initiative": "NGOs-and-Civil-Society",
    "Deep-Sea-Conservation-Coalition": "NGOs-and-Civil-Society",
    # An independent Norwegian certification body - no exploration contract,
    # so not a contractor, and not the Norwegian state either.
    "Dnv": "Technical-and-Certification-Bodies",
    "Dr-Luke-Brander": "Individuals",
    "Edwin-Egede-Mati-Pal-And-Eden-Charles": "Individuals",
    "Friends-of-the-President": "ISA-Bodies-and-Working-Groups",
    "Government-or-Institution": "Unclassified",
    "Ifremer": "Academic-and-Research",
    "Institute-Of-Marine-Affairs": "Academic-and-Research",
    "Institute-for-Advanced-Sustainability-St": "Academic-and-Research",
    "Interim-Director-general-Of-The-Enterpri": "ISA-Bodies-and-Working-Groups",
    "International-Marine-Minerals-Society-i": "Industry-Associations",
    "International-Seabed-Authority": "ISA-Bodies-and-Working-Groups",
    "International-Union-for-the-Conservation": "NGOs-and-Civil-Society",
    "Intersessional-Working-Group": "ISA-Bodies-and-Working-Groups",
    "Intersessional-Working-Group-On-Dr-44-g": "ISA-Bodies-and-Working-Groups",
    "Informal-Working-Group-On-Ice": "ISA-Bodies-and-Working-Groups",
    "Massachusetts-Institute-Of-Technology": "Academic-and-Research",
    # Government ministries distinct from the plain-state submitter folder -
    # kept apart rather than guessed into a state region, since which
    # country's OWN folder they should merge with was not independently
    # verified.
    "Mnre": "Government-Bodies", "Mof-rok": "Government-Bodies",
    "Prof-Lorenzo-Schiano-Di-Pepe": "Individuals",
    "Seafloor-Mineral-Developers-Association": "Industry-Associations",
    "Secretariat": "ISA-Bodies-and-Working-Groups",
    "Tetiaroa-Society": "NGOs-and-Civil-Society",
    "The-Ocean-Foundation": "NGOs-and-Civil-Society",
    "The-Pew-Charitable-Trusts": "NGOs-and-Civil-Society",
    "WODA": "Industry-Associations",
    "Unattributed": "Unclassified",
    "Zhu-Kechao": "Individuals",
}


def resolve(name: str) -> tuple[str, str]:
    if name in STATES:
        return f"States/{STATES[name]}/{name}", "state"
    if name in CONTRACTORS:
        return f"Contractors/{name}", "contractor"
    if name in OTHER:
        return f"Other/{OTHER[name]}/{name}", "other"
    # Anything not in any list is left exactly where it was, named, so a gap
    # in the lookup is visible rather than silently mis-sorted.
    return name, "unclassified-left-as-is"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(str(DB) if args.apply else f"file:{DB}?mode=ro",
                                 uri=not args.apply, timeout=30)
    rows = connection.execute(
        "SELECT row_key, folder FROM folder_proposal "
        "WHERE folder LIKE ?", (PREFIX + "%",)).fetchall()

    updates = []
    for row_key, folder in rows:
        rest = folder[len(PREFIX):]
        name, remainder = rest.split("/", 1) if "/" in rest else (rest, "")
        new_prefix, category = resolve(name)
        new_folder = f"{PREFIX}{new_prefix}" + (f"/{remainder}" if remainder else "")
        updates.append((row_key, new_folder, category))

    print(f"{len(updates):,} documents under Member-and-Stakeholder-Submissions\n")
    why = Counter(c for _, _, c in updates)
    for label, n in why.most_common():
        print(f"  {label:26} {n:>6,}")

    unclassified = {f[len(PREFIX):].split("/")[0]
                    for _, f, c in updates if c == "unclassified-left-as-is"}
    if unclassified:
        print(f"\nNOT in any lookup list ({len(unclassified)} names) - "
              f"still sitting at the old path, needs a decision:")
        for name in sorted(unclassified):
            print(f"   {name}")

    if args.apply:
        connection.executemany(
            "UPDATE folder_proposal SET folder = ? WHERE row_key = ?",
            [(f, rk) for rk, f, _ in updates])
        connection.commit()
        print(f"\nupdated {len(updates):,} rows")

    connection.close()


if __name__ == "__main__":
    main()
