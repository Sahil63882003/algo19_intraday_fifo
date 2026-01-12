import streamlit as st
import pandas as pd
import numpy as np
from collections import deque
import io

# ==============================
# FIFO Processing Function (Cached)
# ==============================
@st.cache_data(show_spinner=False)
def process_fifo(orderbook_df: pd.DataFrame, user_id: str, nfo_carry_df: pd.DataFrame = None, bfo_carry_df: pd.DataFrame = None):
    df = orderbook_df.copy()

    # Fix column names
    cols = df.columns.tolist()
    if len(cols) > 1:
        cols = cols[1:] + ["Status_code"]
    df.columns = cols

    # Filter by status and user
    df = df[df["Status"] == "COMPLETE"]
    df = df[df["User ID"] == user_id.strip()]

    if df.empty:
        return None, "No complete trades found for the selected User ID."

    # Clean Symbol column
    df["Symbol"] = (
        df["Symbol"]
        .astype(str)
        .str.upper()
        .str.replace(" ", "", regex=False)
        .str.extract(r'(\d{5}(PE|CE)|(PE|CE)\d{5})')[0]
        .str.replace(r'(PE|CE)(\d{5})', r'\2\1', regex=True)
    )

    # Split NFO and BFO
    df_nfo = df[df["Exchange"] == "NFO"].copy()
    df_bfo = df[df["Exchange"] == "BFO"].copy()

    # === SAFELY INITIALIZE COLUMNS ===
    for data in [df_nfo, df_bfo]:
        if "PNL" not in data.columns:
            data["PNL"] = 0.0
        data["PNL"] = pd.to_numeric(data["PNL"], errors='coerce').fillna(0.0).astype(float)

        if "Exit_time" not in data.columns:
            data["Exit_time"] = pd.NaT

        if "Net_Quantity" not in data.columns:
            data["Net_Quantity"] = 0

    # === BUG FIX: Smart parsing for carry-forward files ===
    if nfo_carry_df is not None and not nfo_carry_df.empty:
        carry_nfo = nfo_carry_df.copy()
        
        # FLEXIBLE PARSING - handles both original and saved formats
        carry_nfo["Order Time"] = pd.to_datetime(carry_nfo["Order Time"], errors="coerce")
        carry_nfo["Exchange Time"] = pd.to_datetime(carry_nfo["Exchange Time"], errors="coerce")
        
        carry_nfo.drop(columns=["Unnamed: 0"], errors="ignore", inplace=True)
        
        df_nfo = pd.concat([df_nfo, carry_nfo], ignore_index=True)

    if bfo_carry_df is not None and not bfo_carry_df.empty:
        carry_bfo = bfo_carry_df.copy()
        
        carry_bfo["Order Time"] = pd.to_datetime(carry_bfo["Order Time"], errors="coerce")
        carry_bfo["Exchange Time"] = pd.to_datetime(carry_bfo["Exchange Time"], errors="coerce")
        
        carry_bfo.drop(columns=["Unnamed: 0"], errors="ignore", inplace=True)
        
        df_bfo = pd.concat([df_bfo, carry_bfo], ignore_index=True)

    # === Final fallback conversion (safe for all rows) ===
    for data in [df_nfo, df_bfo]:
        data["Order Time"] = pd.to_datetime(data["Order Time"], errors='coerce')
        data["Exchange Time"] = pd.to_datetime(data["Exchange Time"], errors='coerce')


    # === Updated FIFO Engine - Processes trades in the exact order they appear in the DataFrame ===
        # No sorting by time - squaring off happens based on the sequence of rows only
        # Time is used ONLY to set Exit_time on the matched entry trade
        # Handles both long-to-short and short-to-long (close short with later buy)

        def fifo_engine(data: pd.DataFrame):
            if data.empty:
                return pd.DataFrame(), 0.0

            data = data.copy()
            
            # Make Quantity signed: positive for BUY, negative for SELL
            data.loc[data["Transaction"] == "SELL", "Quantity"] = (
                -data.loc[data["Transaction"] == "SELL", "Quantity"].abs()
            )

            result_dfs = []
            total_pnl = 0.0

            for symbol in data["Symbol"].unique():
                sym_df = data[data["Symbol"] == symbol].copy().reset_index(drop=True)

                # IMPORTANT: NO SORTING - process exactly in the order rows are in the DataFrame
                qty = sym_df["Quantity"].values.astype(int)
                price = sym_df["Avg Price"].astype(float).values
                txn = sym_df["Transaction"].values
                t = sym_df["Exchange Time"].values
                remain = np.abs(qty)

                pnl_arr = np.zeros(len(sym_df))
                net_qty_arr = np.zeros(len(sym_df), dtype=int)
                exit_time_arr = np.full(len(sym_df), pd.NaT)

                q = deque()  # stores [idx, remaining_signed_qty, entry_price]
                            # remaining_signed_qty >0 for long, <0 for short

                for i in range(len(sym_df)):
                    current_qty = qty[i]  # signed
                    current_rem = remain[i]

                    if txn[i] == "BUY":  # trying to go/add long
                        if q and q[0][1] < 0:  # there is open short -> close short first
                            need = current_rem
                            while need > 0 and q:
                                s_idx, s_rem, s_px = q[0]  # s_rem is negative
                                matched = min(need, -s_rem)
                                # PNL: closing short = entry_sell_price - exit_buy_price
                                pnl_arr[i] += (s_px - price[i]) * matched
                                need -= matched
                                s_rem += matched  # less negative
                                if s_rem == 0:
                                    exit_time_arr[s_idx] = t[i]
                                    q.popleft()
                                else:
                                    q[0][1] = s_rem
                            # remaining becomes new long
                            if need > 0:
                                q.append([i, need, price[i]])
                        else:
                            q.append([i, current_rem, price[i]])

                    else:  # SELL - trying to go/add short
                        if q and q[0][1] > 0:  # there is open long -> close long first
                            need = current_rem
                            while need > 0 and q:
                                b_idx, b_rem, b_px = q[0]  # b_rem positive
                                matched = min(need, b_rem)
                                # PNL: closing long = exit_sell_price - entry_buy_price
                                pnl_arr[i] += (price[i] - b_px) * matched
                                need -= matched
                                b_rem -= matched
                                if b_rem == 0:
                                    exit_time_arr[b_idx] = t[i]
                                    q.popleft()
                                else:
                                    q[0][1] = b_rem
                            # remaining becomes new short
                            if need > 0:
                                q.append([i, -need, price[i]])
                        else:
                            q.append([i, -current_rem, price[i]])

                    net_qty_arr[i] = 0  # current trade fully processed or added

                # Any remaining open positions in queue
                for open_idx, open_rem, _ in q:
                    net_qty_arr[open_idx] = open_rem

                sym_df["PNL"] = pnl_arr
                sym_df["Net_Quantity"] = net_qty_arr
                sym_df["Exit_time"] = exit_time_arr

                result_dfs.append(sym_df)
                total_pnl += pnl_arr.sum()

            if result_dfs:
                final_df = pd.concat(result_dfs, ignore_index=True)
                return final_df, total_pnl
            else:
                return pd.DataFrame(), 0.0

        # Run FIFO
        final_nfo, pnl_nfo = fifo_engine(df_nfo)
        final_bfo, pnl_bfo = fifo_engine(df_bfo)

        carry_nfo = final_nfo[final_nfo["Net_Quantity"] != 0] if not final_nfo.empty else pd.DataFrame()
        carry_bfo = final_bfo[final_bfo["Net_Quantity"] != 0] if not final_bfo.empty else pd.DataFrame()
        
        # === FIXED: Proper sorting of carry-forward positions by Order Time ===
        for carry_df, name in [(carry_nfo, "NFO"), (carry_bfo, "BFO")]:
            if not carry_df.empty:
                carry_df["Quantity"] = carry_df["Net_Quantity"].abs().astype(int)
                
                # Ensure Order Time is proper datetime
                carry_df["Order Time"] = pd.to_datetime(carry_df["Order Time"], errors='coerce')
                
                # Sort by Order Time (ascending), then Exchange Time as tie-breaker
                carry_df = carry_df.sort_values(
                    by=["Order Time", "Exchange Time"],
                    ascending=True
                ).reset_index(drop=True)
                
                # Reassign back to the correct variable
                if name == "NFO":
                    carry_nfo = carry_df.copy()
                else:
                    carry_bfo = carry_df.copy()

        return (final_nfo, carry_nfo, final_bfo, carry_bfo, pnl_nfo, pnl_bfo), None


# ==============================
# Function to create position summary
# ==============================
def create_position_summary(final_nfo: pd.DataFrame, final_bfo: pd.DataFrame, user_id: str):
    if final_nfo.empty and final_bfo.empty:
        return pd.DataFrame()

    df = pd.concat([final_nfo, final_bfo], ignore_index=True)
    
    if df.empty:
        return pd.DataFrame()

    grouped = df.groupby(['Exchange', 'Symbol'])
    
    rows = []
    sno = 1
    
    for (exchange, symbol), group in grouped:
        # Buys
        buy_mask = group['Quantity'] > 0
        buy_qty = group.loc[buy_mask, 'Quantity'].sum()
        if buy_qty > 0:
            buy_value = (group.loc[buy_mask, 'Quantity'] * group.loc[buy_mask, 'Avg Price']).sum()
            buy_avg = buy_value / buy_qty
        else:
            buy_qty = 0
            buy_value = 0
            buy_avg = 0
        
        # Sells
        sell_mask = group['Quantity'] < 0
        sell_qty = abs(group.loc[sell_mask, 'Quantity'].sum())
        if sell_qty > 0:
            sell_value = abs((group.loc[sell_mask, 'Quantity'] * group.loc[sell_mask, 'Avg Price']).sum())
            sell_avg = sell_value / sell_qty
        else:
            sell_qty = 0
            sell_value = 0
            sell_avg = 0
        
        net_qty = group['Net_Quantity'].sum()
        realized = group['PNL'].sum()
        unrealized = 0.0  # No current LTP available, set to 0
        pl = realized + unrealized
        carry_fwd = 0  # As per sample data
        
        # Only include if there is activity (qty or pnl)
        if buy_qty != 0 or sell_qty != 0 or net_qty != 0 or realized != 0:
            rows.append({
                'S.No.': sno,
                'Product': 'NRML',
                'Exchange': exchange,
                'Symbol': symbol,
                'Net Qty': int(net_qty),
                'Buy Qty': int(buy_qty),
                'Buy Avg Price': round(buy_avg, 2),
                'Buy Value': round(buy_value, 2) if buy_qty else 0,
                'Sell Qty': int(sell_qty),
                'Sell Avg Price': round(sell_avg, 2),
                'Sell Value': round(sell_value, 2) if sell_qty else 0,
                'Carry Fwd Qty': carry_fwd,
                'Realized Profit': round(realized, 2),
                'Unrealized Profit': round(unrealized, 2),
                'P&L': round(pl, 2),
                'UserID': user_id
            })
            sno += 1
    
    if not rows:
        return pd.DataFrame()
    
    summary_df = pd.DataFrame(rows)
    summary_df = summary_df.sort_values(by=['Exchange', 'Symbol']).reset_index(drop=True)
    summary_df['S.No.'] = range(1, len(summary_df) + 1)
    
    return summary_df


# ==============================
# Streamlit App
# ==============================
st.set_page_config(page_title="FIFO PNL Calculator", layout="centered")
st.title("📊 FIFO Orderbook PNL Processor")

st.markdown("""
Upload your daily orderbook and optionally carry-forward positions from previous days.  
The app applies **true FIFO logic** per symbol and computes accurate realized PNL.
""")

st.sidebar.header("⚙️ Settings")
user_id = st.sidebar.text_input("Enter User ID", value="ZZJ13800").strip()

st.subheader("📄 Upload Files")
orderbook_file = st.file_uploader("Daily Orderbook CSV (Required)", type=["csv"])
eod_positions_file = st.file_uploader("EOD Positions CSV (Required)", type=["csv"])

st.markdown("---")
st.subheader("🔄 Carry Forward Positions (Optional)")

col3, col4 = st.columns(2)
with col3:
    use_nfo_carry = st.checkbox("Include NFO Carry Forward")
    nfo_carry_file = None
    if use_nfo_carry:
        nfo_carry_file = st.file_uploader("Upload carry_fwd_pos_NFO.csv", type="csv", key="nfo")

with col4:
    use_bfo_carry = st.checkbox("Include BFO Carry Forward")
    bfo_carry_file = None
    if use_bfo_carry:
        bfo_carry_file = st.file_uploader("Upload carry_fwd_pos_BFO.csv", type="csv", key="bfo")

if st.button("🚀 Process Orderbook", type="primary", use_container_width=True):
    if not orderbook_file or not eod_positions_file:
        st.error("Please upload both the daily orderbook CSV and EOD positions CSV.")
        st.stop()

    if not user_id:
        st.error("Please enter a valid User ID.")
        st.stop()

    with st.spinner("Processing trades using FIFO logic..."):
        try:
            orderbook_df = pd.read_csv(orderbook_file)
            eod_df = pd.read_csv(eod_positions_file,index_col=None)
            nfo_carry_df = pd.read_csv(nfo_carry_file) if use_nfo_carry and nfo_carry_file else None
            bfo_carry_df = pd.read_csv(bfo_carry_file) if use_bfo_carry and bfo_carry_file else None

            result, error = process_fifo(orderbook_df, user_id, nfo_carry_df, bfo_carry_df)

            if error:
                st.error(error)
                st.stop()

            final_nfo, carry_nfo, final_bfo, carry_bfo, pnl_nfo, pnl_bfo = result

            # Create position summary
            position_summary = create_position_summary(final_nfo, final_bfo, user_id)

            # Now perform the merge/update from the notebook logic
            eod_df["extracted"] = (
                eod_df["Symbol"]
                .astype(str)
                .str.upper()
                .str.replace(" ", "", regex=False)   # remove spaces
                .str.extract(r'(\d{5}(PE|CE)|((PE|CE)\d{5}))', expand=False)
                .iloc[:, 0]
                .str.replace(r'(PE|CE)(\d{5})', r'\2\1', regex=True)
            )

            eod_df["key"] = eod_df["UserID"] + eod_df["extracted"]

            position_summary["key"] = position_summary["UserID"] + position_summary["Symbol"]

            # Clean keys
            eod_df["key"]  = eod_df["key"].astype(str).str.upper().str.strip()
            position_summary["key"] = position_summary["key"].astype(str).str.upper().str.strip()

            # Columns that must be updated
            cols  = [
                "Net Qty",
                "Buy Qty",
                "Buy Avg Price",
                "Buy Value",
                "Sell Qty",
                "Sell Avg Price",
                "Sell Value",
                "Carry Fwd Qty",
                "Realized Profit",
                "Unrealized Profit",
                "P&L"
            ]

            df_merged = eod_df.merge(
                position_summary[["key"] + cols],
                on="key",
                how="left",
                suffixes=("", "_new")
            )

            # Update only selected columns
            for c in cols:
                df_merged[c] = df_merged[f"{c}_new"].combine_first(df_merged[c])

            for c in cols:
                df_merged[c] = df_merged[f"{c}_new"].where(
                    df_merged[f"{c}_new"].notna(),
                    df_merged[c]
                )

            df_final = df_merged.drop(columns=[c + "_new" for c in cols])

            df_final = df_final.drop(columns=["key", "extracted"])

            st.session_state.results = {
                "final_nfo_csv": final_nfo.to_csv(index=False),
                "carry_nfo_csv": carry_nfo.to_csv(index=False),
                "final_bfo_csv": final_bfo.to_csv(index=False),
                "carry_bfo_csv": carry_bfo.to_csv(index=False),
                "position_summary_csv": position_summary.to_csv(index=False),
                "updated_positions_csv": df_final.to_csv(index=False),
                "pnl_nfo": pnl_nfo,
                "pnl_bfo": pnl_bfo
            }

            st.success("✅ Processing Complete!")

            col_p1, col_p2 = st.columns(2)
            with col_p1:
                st.metric("**NFO Realized PNL**", f"₹{pnl_nfo:,.2f}")
            with col_p2:
                st.metric("**BFO Realized PNL**", f"₹{pnl_bfo:,.2f}")

        except Exception as e:
            st.error(f"Error during processing: {str(e)}")
            st.info("Please check file format and date columns.")

if "results" in st.session_state:
    st.markdown("---")
    st.subheader("📥 Download Results")

    res = st.session_state.results

    col_dl1, col_dl2 = st.columns(2)

    with col_dl1:
        st.download_button(
            label="📄 final_output_nfo.csv",
            data=res["final_nfo_csv"],
            file_name="final_output_nfo.csv",
            mime="text/csv",
            use_container_width=True
        )
        st.download_button(
            label="📄 carry_fwd_pos_NFO.csv (for tomorrow)",
            data=res["carry_nfo_csv"],
            file_name="carry_fwd_pos_NFO.csv",
            mime="text/csv",
            use_container_width=True
        )

    with col_dl2:
        st.download_button(
            label="📄 final_output_bfo.csv",
            data=res["final_bfo_csv"],
            file_name="final_output_bfo.csv",
            mime="text/csv",
            use_container_width=True
        )
        st.download_button(
            label="📄 carry_fwd_pos_BFO.csv (for tomorrow)",
            data=res["carry_bfo_csv"],
            file_name="carry_fwd_pos_BFO.csv",
            mime="text/csv",
            use_container_width=True
        )

    # Additional download for position summary
    st.download_button(
        label="📄 position_summary.csv",
        data=res["position_summary_csv"],
        file_name="position_summary.csv",
        mime="text/csv",
        use_container_width=True
    )

    # Download for updated positions
    st.download_button(
        label="📄 updated_positions.csv",
        data=res["updated_positions_csv"],
        file_name="updated_positions.csv",
        mime="text/csv",
        use_container_width=True
    )

st.caption("Fixed: Carry-forward Order Time & Exchange Time now correctly preserved — no more null values!")