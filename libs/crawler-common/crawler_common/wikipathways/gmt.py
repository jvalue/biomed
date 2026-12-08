"""Parse the pathway name, revision, WPID and organism encoded in GMT."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Pathway:
    wpid: str
    name: str
    revision: str
    gene_ids: tuple[str, ...]


def normalize_organism(value: str) -> str:
    return " ".join(value.replace("_", " ").split())


def read_gmt(data: bytes, organism: str) -> list[Pathway]:
    pathways: dict[str, Pathway] = {}
    for line_no, line in enumerate(data.decode("utf-8-sig").splitlines(), 1):
        if not line.strip():
            continue
        columns = line.split("\t")
        # WikiPathways puts its metadata in the first field. The second
        # (description) is part of GMT but is not needed for this read model.
        fields = columns[0].rsplit("%", 3)
        if len(fields) != 4 or len(columns) < 2:
            raise ValueError(f"Invalid WikiPathways GMT header on line {line_no}")
        name, revision, wpid, row_organism = (field.strip() for field in fields)
        if not name or not revision or not re.fullmatch(r"WP[0-9]+", wpid):
            raise ValueError(f"Invalid pathway metadata on GMT line {line_no}")
        if normalize_organism(row_organism) != organism:
            raise ValueError(f"Unexpected organism on GMT line {line_no}")
        gene_ids = tuple(dict.fromkeys(gene.strip() for gene in columns[2:]))
        if any(not re.fullmatch(r"[1-9][0-9]*", gene) for gene in gene_ids):
            raise ValueError(f"Invalid Entrez gene ID on GMT line {line_no}")
        if wpid in pathways:
            raise ValueError(f"Duplicate pathway {wpid} on GMT line {line_no}")
        pathways[wpid] = Pathway(wpid, name, revision, gene_ids)
    if not pathways:
        raise ValueError("GMT file contains no pathways")
    return list(pathways.values())
