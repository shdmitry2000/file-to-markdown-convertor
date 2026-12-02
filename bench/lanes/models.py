"""What a page transcription returns when the model answers in structured JSON."""
from __future__ import annotations

from pydantic import BaseModel, Field


class TableRow(BaseModel):
    label: str = Field(description="The row's label cell, as printed (Hebrew stays Hebrew).")
    cells: list[str] = Field(description="Every other cell of the row, as printed, in the table's column order.")
    values: list[float | None] = Field(
        description="The same cells parsed to numbers: (1,234) -> -1234.0, 1,234 -> 1234.0; "
                    "null for a cell that is not a number.")
    is_total: bool = Field(False, description="True for a total / subtotal row (סה\"כ, Total).")


class FinancialTable(BaseModel):
    title: str = ""
    headers: list[str] = Field(description="Column headers, in the table's column order.")
    rows: list[TableRow]

    @property
    def reported_totals(self) -> list[TableRow]:
        return [r for r in self.rows if r.is_total]


class PageExtraction(BaseModel):
    markdown_content: str = Field(description="The whole page as markdown, tables included.")
    tables: list[FinancialTable] = Field(default_factory=list,
                                         description="Every numeric table on the page, structured.")
    extracted_numbers: list[str] = Field(
        default_factory=list,
        description="Every number written in markdown_content, exactly as written there.")


class ChunkPage(PageExtraction):
    page_number: int = Field(description="1-based position of the page within this request.")


class ChunkExtraction(BaseModel):
    pages: list[ChunkPage]
