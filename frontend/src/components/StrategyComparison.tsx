type Action = { label:string; detail:string };
type Path = Action & { later:(Action & {date:string; phase:string})[] };
export type Review = {
  status:string; input_date:string|null; candidate_date:string|null;
  decision:{date:string; phase:string; signal_date:string; code:string; count:number; before:Path; after:Path}|null;
  evidence:string; account:string|null; finding:string; limits:string[]; questions:string[];
};

const date = (day:string) => day.slice(0,4)+"-"+day.slice(4,6)+"-"+day.slice(6);

function ActionPath({title,path}:{title:string; path:Path}) {
  return <div>
    <strong>{title} · {path.label}</strong>
    {path.detail && <p>{path.detail}</p>}
    {path.later.map((row,index)=><p key={index}>
      {date(row.date)} {row.phase} · <b>{row.label}</b> · {row.detail}
    </p>)}
  </div>;
}

export default function StrategyComparison({review}:{review:Review}) {
  const {decision:d} = review;
  return <section className="strategy-review" aria-label="模拟操作复核">
    {(review.input_date || review.candidate_date) && <p>
      {review.input_date && <>共同日期中首次输入变化 {date(review.input_date)}　</>}
      {review.candidate_date && <>首次候选记录变化 {date(review.candidate_date)}</>}
    </p>}
    {d ? <>
      <strong>{review.status} · {date(d.date)} {d.phase} · {d.code}（信号日 {date(d.signal_date)}）</strong>
      {d.count>1 && <p>同一环节有 {d.count} 处分歧，按信号日和代码展示一例。</p>}
      <div className="strategy-paths">
        <ActionPath title="基准" path={d.before}/><ActionPath title="对照" path={d.after}/>
      </div>
    </> : <p>{review.status}</p>}
    {review.account && <strong>{review.account}</strong>}
    {review.finding && <p className="strategy-finding">{review.finding}</p>}
    <small>{review.evidence} {review.limits.join(" ")}</small>
    {review.questions.map(q=><p key={q}><b>待复核</b>　{q}</p>)}
  </section>;
}
