"""Reusable selectable stock dataframe component with pinned columns and K-line modal trigger."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from ui.common import PINNED_STOCK_COLS
from ui.stock_viewer import handle_dataframe_stock_select


def render_selectable_stock_table(
    source_df: pd.DataFrame,
    display_cols: list[str],
    rename_map: dict[str, str],
    *,
    table_key: str,
    source: str,
    code_col: str = "code",
    column_config: dict | None = None,
) -> pd.DataFrame:
    """Render a wide pinned-column stock dataframe and wire single-row click to the K-line modal."""
    clean_df = source_df.reset_index(drop=True)
    event = st.dataframe(
        clean_df[display_cols].rename(columns=rename_map),
        use_container_width=True,
        hide_index=True,
        column_config=PINNED_STOCK_COLS if column_config is None else column_config,
        key=table_key,
        on_select="rerun",
        selection_mode="single-row",
    )
    handle_dataframe_stock_select(
        event,
        clean_df,
        table_key=table_key,
        code_col=code_col,
        source=source,
    )
    return clean_df
