import pytest
from crawler_common.wikipathways.gmt import Pathway, read_gmt


def test_gmt_keeps_metadata_and_deduplicates_gene_memberships():
    data = b"Example with 20% marker%7%WP123%Small_species\tfixture\t101\t102\t101\n"
    assert read_gmt(data, "Small species") == [
        Pathway("WP123", "Example with 20% marker", "7", ("101", "102"))
    ]


@pytest.mark.parametrize(
    ("data", "error"),
    [
        (b"Invalid header", "Invalid WikiPathways GMT header"),
        (b"Example%7%WP123%Other species\tfixture\t101\n", "Unexpected organism"),
        (b"Example%7%WP123%Small species\tfixture\tgene!\n", "Invalid Entrez gene ID"),
        (b"\n", "GMT file contains no pathways"),
    ],
)
def test_gmt_rejects_an_invalid_snapshot(data, error):
    with pytest.raises(ValueError, match=error):
        read_gmt(data, "Small species")
