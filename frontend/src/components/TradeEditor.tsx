import { useState, type FormEvent } from "react";
import { workspace, failure } from "../api/workspace";

export type Write = (action: string, args: object) => Promise<boolean>;
type Execution = { id: number; code: string; name: string; trade_date: string; trade_time: string; side: string;
  price: number; quantity: number; amount: number; commission: number; stamp_duty: number; source: string };
const columns = {trade_date: "日期", code: "代码", side: "买卖", price: "价格", quantity: "数量"};
const today = () => new Date().toLocaleDateString("sv-SE", {timeZone:"Asia/Shanghai"});

export function TradeEntry({write,busy,setReading,markEntry}:{
  write:Write;busy:boolean;setReading:(value:boolean)=>void;markEntry:(dirty:boolean)=>void;
}) {
  const [error, setError] = useState("");
  const [importDirty,markImport]=useState(false);
  const [addDirty,markAdd]=useState(false);
  async function sample() {
    try {
      const {csv} = await workspace<{csv:string}>("trade-sample");
      const a = document.createElement("a");
      a.href = "data:text/csv;base64," + csv; a.download = "交割单示例.csv"; a.click();
    } catch (e) {setError(failure(e));}
  }
  async function upload(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const form = e.currentTarget, data = new FormData(form), file = data.get("file") as File;
    setReading(true); setError("");
    try {
      if (file.size > 23 * 1024 * 1024) { setError("文件过大，请分批导入。"); return; }
      const bytes = await file.arrayBuffer();
      let raw = "";
      for (let i = 0; i < bytes.byteLength; i += 8192)
        raw += String.fromCharCode(...new Uint8Array(bytes.slice(i, i + 8192)));
      const mapping = Object.fromEntries(Object.keys(columns).map(k => [k, String(data.get(k) || "").trim()]));
      if (await write("trade-import", { file:btoa(raw), extension:file.name.split(".").pop()?.toLowerCase(), columns:mapping })) {
        form.reset();markImport(false);markEntry(addDirty);
      }
    } catch { setError("读取文件失败。"); } finally { setReading(false); }
  }
  async function add(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const form = e.currentTarget, fields = Object.fromEntries(new FormData(form));
    if (await write("trade-add", { ...fields, price:Number(fields.price), quantity:Number(fields.quantity),
      fees:Number(fields.fees), trade_time: String(fields.trade_time).padEnd(8, ":00") })) {
      form.reset();markAdd(false);markEntry(importDirty);
    }
  }
  return <details className="panel">
    <summary>导入交割单与手工补录</summary>
    <fieldset className="tool-pair" disabled={busy} style={{border:0,padding:0,margin:0}}>
      <form className="tool-body" onChange={()=>{markImport(true);markEntry(true);}} onSubmit={upload}>
        <div className="tool-row"><strong>券商 CSV / Excel</strong><button type="button" onClick={sample}>下载示例</button></div>
        <input type="file" required name="file" accept=".xls,.xlsx,.csv" aria-label="选择交割单" />
        <div className="tool-fields">{Object.entries(columns).map(([k,t])=>
          <label key={k}>{t}列名<input name={k} placeholder="自动识别" /></label>)}</div>
        <small>请核对文件所属账户。本地流水按成交键去重，重复导入不会更新费用。</small>
        <button className="primary" disabled={busy}>导入并刷新归因</button>
        {error && <p role="alert">{error}</p>}
      </form>
      <form className="tool-body" onChange={()=>{markAdd(true);markEntry(true);}} onSubmit={add}>
        <strong>手工补录</strong>
        <div className="tool-fields">
          <label>日期<input type="date" name="trade_date" required defaultValue={today()} /></label>
          <label>时间<input type="time" step="1" required name="trade_time" defaultValue="09:35:00" /></label>
          <label>方向<select name="side"><option value="BUY">买入</option><option value="SELL">卖出</option></select></label>
          <label>股票代码<input required name="code" pattern="[0-9]{6}" placeholder="六位代码" /></label>
          <label>股票名称<input name="name" /></label>
          <label>成交均价<input required name="price" type="number" min="0.0001" step="any" /></label>
          <label>股数<input required name="quantity" type="number" min="100" defaultValue={1000} /></label>
          <label>总费用<input required name="fees" type="number" min="0" step="any" defaultValue={5} /></label>
          <label>备注<input name="notes" /></label>
        </div>
        <button className="primary" disabled={busy}>添加成交记录</button>
      </form>
    </fieldset>
  </details>;
}

export function Executions({rows, write, busy}: {rows: Execution[]; write: Write; busy: boolean}) {
  return <details className="panel">
    <summary>原始成交流水 · {rows.length} 笔</summary>
    <div className="table-wrap"><table><thead><tr>{["编号","成交时间","股票","方向","价格","股数","金额","佣金","印花税","来源","操作"].map(h=><th key={h}>{h}</th>)}</tr></thead>
      <tbody>{rows.map(r=><tr key={r.id}><td>{r.id}</td><td>{r.trade_date} {r.trade_time}</td>
        <td>{r.code} {r.name}</td><td>{r.side}</td><td>{r.price}</td><td>{r.quantity}</td><td>{r.amount}</td>
        <td>{r.commission}</td><td>{r.stamp_duty}</td><td>{r.source}</td><td>
          <button className="up" disabled={busy} onClick={()=>{
            if(window.confirm("删除流水 #" + r.id + " · " + r.trade_date + " " + r.code + " 并重新撮合？"))
              write("trade-delete",{id:r.id, confirm:String(r.id)});
          }}>删除</button></td></tr>)}</tbody></table></div>
    <div className="tool-body"><button className="up" disabled={busy} onClick={()=>{
      const confirm = window.prompt("将清除全部成交、回合与交易心得。请输入「清空全部交割单」确认。");
      if(confirm === "清空全部交割单") write("trade-clear",{confirm});
    }}>清空全部交割单记录</button></div>
  </details>;
}
export type { Execution };
