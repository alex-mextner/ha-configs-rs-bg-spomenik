export const tick = async () => { for (let i=0; i<8; i++) await Promise.resolve(); };
export function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve=yes; reject=no; });
  return { promise, resolve, reject };
}
export function snapshot(overrides={}) {
  return {
    pair:"tv", session_id:"field-a", revision:"rev-0", focused:true,
    sensitive:false, text:"", selection:{start:0,end:0},
    capabilities:{edit:true,commit:true,close:true,selection:true},
    status:"ready", fresh_at:"2026-11-13T18:00:00Z", ...overrides,
  };
}
export class FakeConnection {
  connected=true;
  calls=[];
  subscriptions=[];
  listeners=new Map();
  unsubscribeCount=0;
  subscribeDeferred=null;
  addEventListener(type, callback) {
    if (!this.listeners.has(type)) this.listeners.set(type,new Set());
    this.listeners.get(type).add(callback);
  }
  removeEventListener(type, callback) { this.listeners.get(type)?.delete(callback); }
  subscribeMessage(callback, message) {
    this.subscriptions.push({callback,message});
    const unsubscribe=()=>{this.unsubscribeCount++;};
    return this.subscribeDeferred ? this.subscribeDeferred.promise.then(()=>unsubscribe) : Promise.resolve(unsubscribe);
  }
  sendMessagePromise(message) {
    const request={message,...deferred()};
    this.calls.push(request);
    return request.promise;
  }
  emit(value,index=this.subscriptions.length-1) { this.subscriptions[index].callback(value); }
  event(type) {
    if(type==="disconnected") this.connected=false;
    if(type==="ready") this.connected=true;
    for(const cb of this.listeners.get(type)||[]) cb(this);
  }
}
