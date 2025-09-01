"""
portfolio_app_full.py
Tkinter desktop app: quản lý vốn, mua/bán, holdings, lịch sử, snapshot giá, pie chart, export.
"""
import sqlite3
from datetime import datetime, date
import threading
import traceback

import pandas as pd
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
import matplotlib.pyplot as plt
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
# Hàm lấy giá hiện tại (ưu tiên VN -> quốc tế)
def get_current_price(ticker):
    try:
        # --- Với cổ phiếu Việt Nam ---
        from vnstock import stock_historical_data
        symbol = ticker.replace(".VN", "").upper()  # chuẩn hóa tên mã
        df = stock_historical_data(
            symbol=symbol,
            start_date="2024-08-01",
            end_date="2025-09-01",
            resolution="1D",
            type="stock"
        )
        if not df.empty:
            return float(df["close"].iloc[-1])
    except Exception as e:
        print(f"Lỗi vnstock với {ticker}: {e}")

    try:
        # --- Với cổ phiếu quốc tế ---
        import yfinance as yf
        data = yf.download(ticker, period="1d")
        if not data.empty:
            return float(data["Close"].iloc[-1])
    except Exception as e:
        print(f"Lỗi yfinance với {ticker}: {e}")

    return None


# Try imports for price sources
try:
    import vnstock as vs
except Exception:
    vs = None
import yfinance as yf

DB_FILE = "portfolio.db"
FEE_RATE = 0.0003  # 0.03%


# --------------------------
# Database helpers
# --------------------------
def get_conn():
    return sqlite3.connect(DB_FILE)


def init_db():
    conn = get_conn()
    cur = conn.cursor()
    # Capital (nạp vốn)
    cur.execute(
        """
    CREATE TABLE IF NOT EXISTS Capital(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        date TEXT,
        amount REAL
    );
    """
    )
    # Transactions: BUY/SELL (store fee and value)
    cur.execute(
        """
    CREATE TABLE IF NOT EXISTS Transactions(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        date TEXT,
        ticker TEXT,
        type TEXT,           -- BUY / SELL / CAPITAL
        price REAL,
        quantity INTEGER,
        value REAL,          -- price * quantity
        fee REAL
    );
    """
    )
    # Holdings
    cur.execute(
        """
    CREATE TABLE IF NOT EXISTS Holdings(
        ticker TEXT PRIMARY KEY,
        total_quantity INTEGER,
        average_price REAL
    );
    """
    )
    # Prices snapshots per ticker and date
    cur.execute(
        """
    CREATE TABLE IF NOT EXISTS Prices(
        ticker TEXT,
        date TEXT,
        close REAL,
        PRIMARY KEY(ticker, date)
    );
    """
    )
    # NAV snapshots
    cur.execute(
        """
    CREATE TABLE IF NOT EXISTS Snapshots(
        date TEXT PRIMARY KEY,
        nav REAL
    );
    """
    )
    conn.commit()
    conn.close()


# --------------------------
# Business logic
# --------------------------
def add_capital(amount):
    conn = get_conn()
    cur = conn.cursor()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur.execute("INSERT INTO Capital(date, amount) VALUES(?, ?)", (now, amount))
    # also record as transaction type CAPITAL for easy history
    cur.execute(
        "INSERT INTO Transactions(date, ticker, type, price, quantity, value, fee) VALUES(?,?,?,?,?,?,?)",
        (now, None, "CAPITAL", None, None, amount, 0.0),
    )
    conn.commit()
    conn.close()


def record_buy(ticker: str, price: float, qty: int):
    ticker = ticker.upper()
    conn = get_conn()
    cur = conn.cursor()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    value = price * qty
    fee = value * FEE_RATE
    cur.execute(
        "INSERT INTO Transactions(date, ticker, type, price, quantity, value, fee) VALUES(?,?,?,?,?,?,?)",
        (now, ticker, "BUY", price, qty, value, fee),
    )
    # update holdings
    cur.execute("SELECT total_quantity, average_price FROM Holdings WHERE ticker=?", (ticker,))
    row = cur.fetchone()
    if row:
        old_qty, old_avg = row
        new_qty = old_qty + qty
        new_avg = (old_avg * old_qty + price * qty) / new_qty
        cur.execute(
            "UPDATE Holdings SET total_quantity=?, average_price=? WHERE ticker=?",
            (new_qty, new_avg, ticker),
        )
    else:
        cur.execute(
            "INSERT INTO Holdings(ticker, total_quantity, average_price) VALUES(?,?,?)",
            (ticker, qty, price),
        )
    conn.commit()
    conn.close()


def record_sell(ticker: str, price: float, qty: int):
    ticker = ticker.upper()
    conn = get_conn()
    cur = conn.cursor()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    value = price * qty
    fee = value * FEE_RATE
    cur.execute(
        "INSERT INTO Transactions(date, ticker, type, price, quantity, value, fee) VALUES(?,?,?,?,?,?,?)",
        (now, ticker, "SELL", price, qty, value, fee),
    )
    # update holdings
    cur.execute("SELECT total_quantity, average_price FROM Holdings WHERE ticker=?", (ticker,))
    row = cur.fetchone()
    if not row:
        conn.commit()
        conn.close()
        raise ValueError("Không có cổ phiếu để bán")
    old_qty, old_avg = row
    if qty > old_qty:
        conn.commit()
        conn.close()
        raise ValueError("Số lượng bán lớn hơn nắm giữ")
    new_qty = old_qty - qty
    if new_qty > 0:
        cur.execute("UPDATE Holdings SET total_quantity=? WHERE ticker=?", (new_qty, ticker))
    else:
        cur.execute("DELETE FROM Holdings WHERE ticker=?", (ticker,))
    conn.commit()
    conn.close()


def get_cash_balance() -> float:
    conn = get_conn()
    cur = conn.cursor()
    # total capital (from Capital table)
    cur.execute("SELECT COALESCE(SUM(amount),0) FROM Capital")
    capital = cur.fetchone()[0] or 0.0
    # total buy outflow: sum(value+fee)
    cur.execute("SELECT COALESCE(SUM(value+fee),0) FROM Transactions WHERE type='BUY'")
    buy_out = cur.fetchone()[0] or 0.0
    # total sell inflow: sum(value-fee)
    cur.execute("SELECT COALESCE(SUM(value-fee),0) FROM Transactions WHERE type='SELL'")
    sell_in = cur.fetchone()[0] or 0.0
    conn.close()
    return capital - buy_out + sell_in


# --------------------------
# Price retrieval
# - tries vnstock (if installed) then yfinance (.VN) then stored Price
# --------------------------
def fetch_price_for_ticker(ticker: str) -> float:
    ticker = ticker.upper()
    # 1) try vnstock
    if vs:
        try:
            # try current day's data: vs.stock_historical_data expects ticker like "HPG"
            df = vs.stock_historical_data(ticker, start_date=date.today().isoformat(), end_date=date.today().isoformat(), resolution="1D")
            if not df.empty:
                close = float(df["close"].iloc[-1])
                _save_price(ticker, close)
                return close
        except Exception:
            pass
    # 2) try yfinance — add .VN suffix if not present
    try:
        q = ticker
        if not ticker.endswith(".VN") and not ticker.endswith(".HN") and not ticker.endswith(".UPCOM"):
            q = ticker + ".VN"
        d = yf.Ticker(q).history(period="1d")
        if not d.empty:
            close = float(d["Close"].iloc[-1])
            _save_price(ticker, close)
            return close
    except Exception:
        pass
    # 3) fallback to last stored price in Prices table
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT close FROM Prices WHERE ticker=? ORDER BY date DESC LIMIT 1", (ticker,))
    r = cur.fetchone()
    conn.close()
    if r:
        return float(r[0])
    # no price available
    return None


def _save_price(ticker: str, close: float):
    conn = get_conn()
    cur = conn.cursor()
    today = datetime.now().strftime("%Y-%m-%d")
    try:
        cur.execute("INSERT OR REPLACE INTO Prices(ticker, date, close) VALUES(?,?,?)", (ticker, today, close))
        conn.commit()
    finally:
        conn.close()


# --------------------------
# Snapshot NAV: fetch prices for all holdings, compute NAV and save
# --------------------------
def snapshot_nav():
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT ticker, total_quantity FROM Holdings")
    holdings = cur.fetchall()
    nav = 0.0
    for ticker, qty in holdings:
        price = fetch_price_for_ticker(ticker)
        if price is None:
            continue
        nav += price * qty
    # add cash
    cash = get_cash_balance()
    nav += cash
    today = datetime.now().strftime("%Y-%m-%d")
    cur.execute("INSERT OR REPLACE INTO Snapshots(date, nav) VALUES(?, ?)", (today, nav))
    conn.commit()
    conn.close()
    return nav


# --------------------------
# Reporting helpers
# --------------------------
def get_holdings_df() -> pd.DataFrame:
    conn = get_conn()
    try:
        df = pd.read_sql("SELECT * FROM Holdings", conn)
    finally:
        conn.close()
    if df.empty:
        return df
    # fetch current price for each ticker (but don't block UI too long)
    prices = []
    for t in df["ticker"]:
        p = fetch_price_for_ticker(t)
        prices.append(p if p is not None else 0.0)
    df["current_price"] = prices
    df["cost_value"] = df["total_quantity"] * df["average_price"]
    df["market_value"] = df["total_quantity"] * df["current_price"]
    df["pnl"] = df["market_value"] - df["cost_value"]
    df["pnl_pct"] = df.apply(lambda r: (r["pnl"] / r["cost_value"] * 100) if r["cost_value"] and r["cost_value"] != 0 else 0.0, axis=1)
    return df


def get_transactions_df() -> pd.DataFrame:
    conn = get_conn()
    try:
        df = pd.read_sql("SELECT * FROM Transactions ORDER BY date DESC", conn)
    finally:
        conn.close()
    return df


# --------------------------
# Export functions
# --------------------------
def export_all_excel(folder=None):
    if folder is None:
        folder = filedialog.askdirectory(title="Chọn thư mục lưu file Excel")
        if not folder:
            return
    conn = get_conn()
    try:
        pd.read_sql("SELECT * FROM Holdings", conn).to_excel(f"{folder}/holdings.xlsx", index=False)
        pd.read_sql("SELECT * FROM Transactions", conn).to_excel(f"{folder}/transactions.xlsx", index=False)
        pd.read_sql("SELECT * FROM Snapshots", conn).to_excel(f"{folder}/snapshots.xlsx", index=False)
        messagebox.showinfo("Export", f"Đã xuất Excel vào {folder}")
    finally:
        conn.close()


# --------------------------
# UI: Tkinter
# --------------------------
class PortfolioApp:
    def __init__(self, root):
        self.root = root
        root.title("Quản lý danh mục đầu tư")
        root.geometry("1100x700")

        # Notebook with tabs
        self.nb = ttk.Notebook(root)
        self.tab_port = ttk.Frame(self.nb)
        self.tab_hist = ttk.Frame(self.nb)
        self.tab_chart = ttk.Frame(self.nb)
        self.nb.add(self.tab_port, text="Danh mục")
        self.nb.add(self.tab_hist, text="Lịch sử")
        self.nb.add(self.tab_chart, text="Biểu đồ")
        self.nb.pack(fill="both", expand=True)

        self._build_port_tab()
        self._build_hist_tab()
        self._build_chart_tab()

        # Bottom control frame
        ctrl = ttk.Frame(root)
        ctrl.pack(fill="x", pady=6)
        ttk.Button(ctrl, text="Snapshot (lấy giá lưu NAV)", command=self._threaded_snapshot).pack(side="left", padx=6)
        ttk.Button(ctrl, text="Export Excel", command=lambda: export_all_excel()).pack(side="left", padx=6)
        ttk.Button(ctrl, text="Reset DB (xóa dữ liệu)", command=self.reset_db_prompt).pack(side="left", padx=6)

        # initial refresh
        self.refresh_all()

    def _build_port_tab(self):
        frame_top = ttk.Frame(self.tab_port)
        frame_top.pack(fill="both", expand=True, padx=6, pady=6)

        cols = ("Mã CP", "Số lượng", "Giá vốn TB", "Giá hiện tại", "Giá trị vốn", "Giá trị hiện tại", "Lãi/Lỗ", "Lãi/Lỗ %")
        self.tree_hold = ttk.Treeview(frame_top, columns=cols, show="headings", height=18)
        for c in cols:
            self.tree_hold.heading(c, text=c)
            self.tree_hold.column(c, anchor="center", width=120)
        vsb = ttk.Scrollbar(frame_top, orient="vertical", command=self.tree_hold.yview)
        self.tree_hold.configure(yscroll=vsb.set)
        self.tree_hold.pack(side="left", fill="both", expand=True)
        vsb.pack(side="left", fill="y")

        # Right side: pie chart canvas will be here
        frame_right = ttk.Frame(frame_top, width=300)
        frame_right.pack(side="left", fill="both", expand=False, padx=8)
        self.fig = plt.Figure(figsize=(4, 4))
        self.ax = self.fig.add_subplot(111)
        self.canvas = FigureCanvasTkAgg(self.fig, master=frame_right)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)

        # Form for operations
        frm = ttk.Frame(self.tab_port)
        frm.pack(fill="x", padx=6, pady=6)
        ttk.Label(frm, text="Ticker").grid(row=0, column=0, padx=4)
        self.e_ticker = ttk.Entry(frm, width=10)
        self.e_ticker.grid(row=0, column=1, padx=4)

        ttk.Label(frm, text="Giá").grid(row=0, column=2, padx=4)
        self.e_price = ttk.Entry(frm, width=12)
        self.e_price.grid(row=0, column=3, padx=4)

        ttk.Label(frm, text="SL").grid(row=0, column=4, padx=4)
        self.e_qty = ttk.Entry(frm, width=12)
        self.e_qty.grid(row=0, column=5, padx=4)

        ttk.Label(frm, text="Nạp vốn").grid(row=0, column=6, padx=4)
        self.e_capital = ttk.Entry(frm, width=16)
        self.e_capital.grid(row=0, column=7, padx=4)

        ttk.Button(frm, text="Mua", command=self.on_buy).grid(row=1, column=0, pady=6)
        ttk.Button(frm, text="Bán", command=self.on_sell).grid(row=1, column=1)
        ttk.Button(frm, text="Nạp vốn", command=self.on_capital).grid(row=1, column=2)
        ttk.Button(frm, text="Cập nhật danh mục", command=self.refresh_all).grid(row=1, column=3)
        ttk.Button(frm, text="Vẽ tỷ trọng", command=self.draw_pie).grid(row=1, column=4)

        # Bottom summary labels: cash, total market value, NAV
        sumfrm = ttk.Frame(self.tab_port)
        sumfrm.pack(fill="x", padx=6, pady=6)
        self.lbl_cash = ttk.Label(sumfrm, text="Cash: 0")
        self.lbl_cash.pack(side="left", padx=8)
        self.lbl_market = ttk.Label(sumfrm, text="Market Value: 0")
        self.lbl_market.pack(side="left", padx=8)
        self.lbl_nav = ttk.Label(sumfrm, text="NAV: 0")
        self.lbl_nav.pack(side="left", padx=8)

    def _build_hist_tab(self):
        frm = ttk.Frame(self.tab_hist)
        frm.pack(fill="both", expand=True, padx=6, pady=6)
        cols = ("date", "ticker", "type", "price", "quantity", "value", "fee")
        self.tree_hist = ttk.Treeview(frm, columns=cols, show="headings", height=25)
        for c in cols:
            self.tree_hist.heading(c, text=c)
            self.tree_hist.column(c, anchor="center", width=120)
        vsb = ttk.Scrollbar(frm, orient="vertical", command=self.tree_hist.yview)
        self.tree_hist.configure(yscroll=vsb.set)
        self.tree_hist.pack(side="left", fill="both", expand=True)
        vsb.pack(side="left", fill="y")
        ttk.Button(self.tab_hist, text="Refresh History", command=self.refresh_history).pack(pady=4)

    def _build_chart_tab(self):
        frm = ttk.Frame(self.tab_chart)
        frm.pack(fill="both", expand=True, padx=6, pady=6)
        ttk.Button(frm, text="Vẽ Pie tỷ trọng", command=self.draw_pie).pack(pady=6)
        ttk.Button(frm, text="Vẽ NAV theo ngày", command=self.draw_nav_series).pack(pady=6)
        self.chart_frame = ttk.Frame(frm)
        self.chart_frame.pack(fill="both", expand=True)

    # ----------------------
    # Actions
    # ----------------------
    def on_buy(self):
        try:
            t = self.e_ticker.get().strip().upper()
            p = float(self.e_price.get())
            q = int(self.e_qty.get())
            if not t:
                messagebox.showwarning("Input", "Nhập ticker")
                return
            record_buy(t, p, q)
            messagebox.showinfo("OK", f"Mua {q} {t} @ {p}")
            self.refresh_all()
        except Exception as e:
            messagebox.showerror("Lỗi", str(e))

    def on_sell(self):
        try:
            t = self.e_ticker.get().strip().upper()
            p = float(self.e_price.get())
            q = int(self.e_qty.get())
            if not t:
                messagebox.showwarning("Input", "Nhập ticker")
                return
            record_sell(t, p, q)
            messagebox.showinfo("OK", f"Bán {q} {t} @ {p}")
            self.refresh_all()
        except Exception as e:
            messagebox.showerror("Lỗi", str(e))

    def on_capital(self):
        try:
            amt = float(self.e_capital.get())
            add_capital(amt)
            messagebox.showinfo("OK", f"Nạp vốn {amt}")
            self.refresh_all()
        except Exception as e:
            messagebox.showerror("Lỗi", str(e))

    def refresh_all(self):
        # refresh holdings table and pie and summary
        try:
            df = get_holdings_df()
            # clear tree
            for r in self.tree_hold.get_children():
                self.tree_hold.delete(r)
            total_market = 0.0
            total_cost = 0.0
            for idx, row in df.iterrows():
                total_market += row["market_value"]
                total_cost += row["cost_value"]
                pnl = row["pnl"]
                pnl_pct = row["pnl_pct"]
                vals = (
                    row["ticker"],
                    int(row["total_quantity"]),
                    f"{row['average_price']:,.0f}",
                    f"{row['current_price']:,.0f}",
                    f"{row['cost_value']:,.0f}",
                    f"{row['market_value']:,.0f}",
                    f"{pnl:,.0f}",
                    f"{pnl_pct:.2f}%",
                )
                item = self.tree_hold.insert("", "end", values=vals)
                # color by pnl sign
                if pnl >= 0:
                    self.tree_hold.item(item, tags=("gain",))
                else:
                    self.tree_hold.item(item, tags=("loss",))
            # tags colors
            self.tree_hold.tag_configure("gain", background="#e6fff0")
            self.tree_hold.tag_configure("loss", background="#fff0f0")

            # show cash row separately (as last)
            cash = get_cash_balance()
            self.tree_hold.insert("", "end", values=("CASH", "-", "-", "-", "-", f"{cash:,.0f}", "-", "-"))

            # update summary
            self.lbl_cash.config(text=f"Cash: {cash:,.0f}")
            self.lbl_market.config(text=f"Market Value: {total_market:,.0f}")
            self.lbl_nav.config(text=f"NAV: {total_market + cash:,.0f}")

            # update pie chart
            self.draw_pie()
            # refresh history
            self.refresh_history()
        except Exception as e:
            traceback.print_exc()
            messagebox.showerror("Lỗi refresh", str(e))

    def refresh_history(self):
        try:
            df = get_transactions_df()
            for r in self.tree_hist.get_children():
                self.tree_hist.delete(r)
            for idx, row in df.iterrows():
                vals = (
                    row["date"],
                    row["ticker"] if pd.notna(row["ticker"]) else "",
                    row["type"],
                    f"{row['price']:,}" if pd.notna(row["price"]) else "",
                    f"{int(row['quantity'])}" if pd.notna(row["quantity"]) else "",
                    f"{row['value']:,}" if pd.notna(row["value"]) else "",
                    f"{row['fee']:,}" if pd.notna(row["fee"]) else "",
                )
                self.tree_hist.insert("", "end", values=vals)
        except Exception as e:
            traceback.print_exc()
            messagebox.showerror("Lỗi history", str(e))

    def draw_pie(self):
        # draw pie of market_value per ticker + cash slice
        try:
            df = get_holdings_df()
            labels = []
            sizes = []
            for _, r in df.iterrows():
                if r["market_value"] > 0:
                    labels.append(r["ticker"])
                    sizes.append(r["market_value"])
            cash = get_cash_balance()
            if cash > 0:
                labels.append("CASH")
                sizes.append(cash)
            self.ax.clear()
            if sizes:
                self.ax.pie(sizes, labels=labels, autopct="%1.1f%%", startangle=90)
                self.ax.set_title("Tỷ trọng danh mục")
            else:
                self.ax.text(0.5, 0.5, "No data", ha="center")
            self.canvas.draw()
        except Exception as e:
            traceback.print_exc()
            messagebox.showerror("Lỗi vẽ pie", str(e))

    def draw_nav_series(self):
        try:
            conn = get_conn()
            df = pd.read_sql("SELECT * FROM Snapshots ORDER BY date", conn)
            conn.close()
            # clear chart frame and draw
            for w in self.chart_frame.winfo_children():
                w.destroy()
            fig = plt.Figure(figsize=(7, 4))
            ax = fig.add_subplot(111)
            if not df.empty:
                ax.plot(pd.to_datetime(df["date"]), df["nav"], marker="o")
                ax.set_title("NAV theo ngày")
                ax.set_ylabel("NAV")
                ax.grid(True)
            else:
                ax.text(0.5, 0.5, "No snapshots", ha="center")
            canvas = FigureCanvasTkAgg(fig, master=self.chart_frame)
            canvas.get_tk_widget().pack(fill="both", expand=True)
            canvas.draw()
        except Exception as e:
            traceback.print_exc()
            messagebox.showerror("Lỗi NAV chart", str(e))

    def _threaded_snapshot(self):
        thr = threading.Thread(target=self._do_snapshot_thread, daemon=True)
        thr.start()

    def _do_snapshot_thread(self):
        try:
            nav = snapshot_nav()
            messagebox.showinfo("Snapshot", f"NAV {nav:,.0f} đã lưu")
            self.refresh_all()
        except Exception as e:
            traceback.print_exc()
            messagebox.showerror("Lỗi snapshot", str(e))

    def reset_db_prompt(self):
        if messagebox.askyesno("Reset DB", "Xóa file database hiện tại? Toàn bộ dữ liệu sẽ mất. Tiếp tục?"):
            try:
                conn = get_conn()
                conn.close()
                import os
                os.remove(DB_FILE)
            except Exception:
                pass
            init_db()
            messagebox.showinfo("Reset", "Database đã được tạo mới.")
            self.refresh_all()


# --------------------------
# Run app
# --------------------------
def main():
    init_db()
    root = tk.Tk()
    app = PortfolioApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
