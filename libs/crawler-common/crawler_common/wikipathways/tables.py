"""Tables shared by the WikiPathways importer and the GraphQL reader."""

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    MetaData,
    Table,
    Text,
)

SCHEMA = "wikipathways"
metadata = MetaData(schema=SCHEMA)

gmt_import = Table(
    "gmt_import",
    metadata,
    Column("organism", Text, primary_key=True),
    Column("release", Date, nullable=False),
    Column("completed_at", DateTime(timezone=True), nullable=False),
    Column("run_id", Text, nullable=False),
    Column("bucket", Text, nullable=False),
    Column("object_key", Text, nullable=False),
    Column("sha256", Text, nullable=False),
)

pathway = Table(
    "pathway",
    metadata,
    Column("organism", Text, ForeignKey(gmt_import.c.organism), primary_key=True),
    Column("wpid", Text, primary_key=True),
    Column("name", Text, nullable=False),
    Column("revision", Text, nullable=False),
    Index("ix_pathway_wpid", "wpid"),
)

pathway_gene = Table(
    "pathway_gene",
    metadata,
    Column("organism", Text, primary_key=True),
    Column("wpid", Text, primary_key=True),
    Column("gene_id", Text, primary_key=True),
    ForeignKeyConstraint(
        ["organism", "wpid"], [pathway.c.organism, pathway.c.wpid], ondelete="CASCADE"
    ),
    Index("ix_pathway_gene_lookup", "gene_id", "organism", "wpid"),
)
