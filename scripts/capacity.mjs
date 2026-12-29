// Isolated loopback-only open-loop workload, including dispatch delay in latency.
import http from 'node:http';
import crypto from 'node:crypto';
import {setTimeout as sleep} from 'node:timers/promises';
import {performance} from 'node:perf_hooks';
const [rate,seconds,...ports] = process.argv.slice(2).map(Number);
const burst=Number(process.env.NOVA_LAB_BURST??1);
if(process.env.NOVA_LOAD_LAB!=='yes'|| ![rate,seconds,burst,...ports].every(Number.isSafeInteger) || burst<1||burst>256||
 !ports.length || ports.some(p=>p<9400||p>9410) || rate<1||rate>500||seconds<1||seconds>120)
  throw Error('Run only against dedicated lab workers on 127.0.0.1:9400 to 9410');
const token=JSON.parse(process.env.INGEST_API_TOKENS)['local-ingestor'];
if(!token) throw Error('Missing lab client');
const agent=new http.Agent({keepAlive:true,maxSockets:128});
const run=crypto.randomUUID();
const markets=['SOL/USDC','JUP/USDC','ETH/USDT','BTC/USD','RAY/USDC','SOL/USDT','JUP/USDT'];
const successful=[],codes={},completed=[],dispatch=[],unavailable={};
// Keep only known classifications, never untrusted response text or headers.
const causes=new Map([
 ['Ingest queue full','ingest_queue'],
 ['Admission control unavailable','admission'],
 ['Trade storage unavailable','storage'],
 ['Event queue unavailable','outbox'],
 ['Access journal unavailable','audit']
]);
function source(res,data){
 if(data==='Service Unavailable' && res.headers['content-type']==='text/plain; charset=utf-8' &&
    res.headers.connection==='close')return 'uvicorn';
 try{return causes.get(JSON.parse(data).error)??'unknown'}catch{return 'unknown'}
}
let pending=0,high=0,activeStart=0;
function write(i,due){
 const large=i%23===0;
 const event={symbol:markets[i%markets.length],side:i%5<3?'BUY':'SELL',price:large?'1100':'15.25',quantity:large?'1000':'2',exchange_id:'capacity-lab',trade_id:run+'-'+i};
 const body=JSON.stringify(event);
 dispatch.push(performance.now()-due);
 pending++;high=Math.max(high,pending);
 return new Promise(resolve=>{
  let done=false;
  function finish(code,ok=false){
   if(done)return;done=true;pending--;
   const now=performance.now();
   codes[code]=(codes[code]||0)+1;
   if(ok){successful.push(now-due);completed.push(now-activeStart)}
   resolve()
  }
  const req=http.request({host:'127.0.0.1',port:ports[i%ports.length],agent,path:'/api/v1/trades/ingest/',method:'POST',
    headers:{Authorization:'Bearer '+token,'Content-Type':'application/json','Content-Length':Buffer.byteLength(body)}},res=>{
     let data='';
     res.on('data',b=>data+=b);
     res.on('error',()=>finish('read_error'));
     res.on('end',()=>{
      if(done)return;
      if(res.statusCode===503){
       const key=source(res,data);
       unavailable[key]=(unavailable[key]||0)+1
      }
      if(res.statusCode!==201)return finish(String(res.statusCode));
      try{
       const obj=JSON.parse(data);
       const expected=large?'1100000':'30.5';
       const amount=obj.notional.replace(/(\.\d*?)0+$/,'$1').replace(/\.$/,'');
       if(obj.symbol!==event.symbol||obj.side!==event.side||obj.risk.is_high_risk!==large||amount!==expected)return finish('contract');
       finish('201',true);
      }catch{finish('contract')}
     })
  });
  req.setTimeout(5000,()=>req.destroy());
  req.on('error',()=>finish('connection'));
  req.end(body)
 });
}
const tasks=[];activeStart=performance.now();const started=new Date().toISOString();
for(let i=0;i<rate*seconds;i++){
 const due=activeStart+1000*(i-i%burst)/rate;
 const remaining=due-performance.now();if(remaining>0)await sleep(remaining);
 if(pending>=256){codes.client_limit=(codes.client_limit||0)+1;continue}
 tasks.push(write(i,due));
}
await Promise.all(tasks);agent.destroy();
const elapsed=Math.max(seconds,(performance.now()-activeStart)/1000);
function percentile(values,p){const s=values.slice().sort((a,b)=>a-b);return s.length?Math.ceil(s[Math.ceil(s.length*p)-1]):null}
const total=seconds*rate,n=successful.length;
const report={run,started,rate,seconds,burst,replicas:ports.length,total,dispatched:tasks.length,elapsed,success:n,unavailable,
 successful_rps:n/elapsed,inside_window:completed.filter(t=>t<=seconds*1000).length,error_rate:(total-n)/total,
 max_in_flight:high,dispatch_p99_ms:percentile(dispatch,.99),p50:percentile(successful,.5),p95:percentile(successful,.95),p99:percentile(successful,.99),codes};
report.passed=report.successful_rps>=300 && report.error_rate<.01 && n>0 && report.p95<250 && report.p99<500;
console.log(JSON.stringify(report,null,2));
