/* CEP Chromium client; Promise + XHR are supported by CEP 11/12. */
(function(root) {
    'use strict';
    var BASE='http://127.0.0.1:8767';
    var MAX_RECEIPTS=64;
    function request(path,token,body) {
        return new Promise(function(resolve,reject) {
            var xhr=new XMLHttpRequest(); xhr.open(body===undefined?'GET':'POST',BASE+path); xhr.timeout=5000;
            xhr.setRequestHeader('Authorization','Bearer '+token);
            if(body!==undefined) xhr.setRequestHeader('Content-Type','application/json');
            xhr.onload=function() { if(xhr.status<200 || xhr.status>=300) { var e=new Error('Bridge HTTP error'); e.status=xhr.status; reject(e); return; } try { resolve(JSON.parse(xhr.responseText)); } catch(e) { reject(new Error('Invalid bridge JSON')); } };
            xhr.onerror=xhr.ontimeout=xhr.onabort=function() { reject(new Error('Bridge unavailable')); };
            xhr.send(body===undefined?null:JSON.stringify(body));
        });
    }
    function literal(value) { return JSON.stringify(value).replace(/\u2028/g,'\\u2028').replace(/\u2029/g,'\\u2029'); }
    function createHost(cep) {
        function evaluate(script) { return new Promise(function(resolve,reject) { if(!cep || typeof cep.evalScript!=='function') { reject(new Error('Open this panel inside After Effects')); return; } cep.evalScript(script,function(result) { if(result==='EvalScript error.') reject(new Error('After Effects script failed')); else resolve(result); }); }); }
        return {
            load:function() {
                var path=decodeURI(cep.getSystemPath('extension')).replace(/^file:\/\//,'').replace(/^\/(?:([A-Za-z]:))/, '$1');
                // Only fixed, packaged file names reach $.evalFile; no caller-supplied scripts.
                return evaluate('(function(){try{$.evalFile(new File('+literal(path+'/jsx/json.jsx')+'));$.evalFile(new File('+literal(path+'/jsx/dispatcher.jsx')+'));return "ready";}catch(e){return "load failed";}}())').then(function(v) { if(v!=='ready') throw new Error('Cannot load packaged After Effects dispatcher'); });
            },
            dispatch:function(job) { return evaluate('AEMCP.dispatch('+literal(JSON.stringify(job))+')').then(function(v) { var result=JSON.parse(v); if(!result || typeof result!=='object' || Array.isArray(result)) throw new Error('Invalid host result'); return result; }); }
        };
    }
    function createClient(options) {
        var transport=options.transport||request,schedule=options.schedule||setTimeout,cancel=options.cancel||clearTimeout,status=options.status||function(){},dispatch=options.dispatch;
        var configuredHbMs=(typeof options.heartbeatIntervalMs==='number' && isFinite(options.heartbeatIntervalMs) && options.heartbeatIntervalMs>=10)?options.heartbeatIntervalMs:15000;
        var running=false,busy=false,token='',timer=null,hbTimer=null,stopHeartbeat=null,generation=0,pending=null,receipts=Object.create(null),receiptOrder=[],receiptCount=0;
        function pruneReceipts(limit) {
            while(receiptOrder.length>limit) {
                var oldId=receiptOrder.shift();
                if(pending && oldId===pending.id) {
                    receiptOrder.push(oldId);
                    if(receiptOrder.length<=1) break;
                    continue;
                }
                delete receipts[oldId];
            }
            receiptCount=receiptOrder.length;
        }
        function remember(job,result) {
            pending={id:job.id,result:result};
            if(!Object.prototype.hasOwnProperty.call(receipts,job.id)) receiptOrder.push(job.id);
            receipts[job.id]=pending;
            pruneReceipts(MAX_RECEIPTS);
        }
        function failure(code,message,unknown) { return {success:false,error:{code:code,message:message},outcome_unknown:unknown}; }
        function report(message) { status(message,running,busy); }
        function disconnect() {
            running=false; generation++;
            if(timer!==null) { cancel(timer); timer=null; }
            if(stopHeartbeat) { stopHeartbeat(); stopHeartbeat=null; }
            else if(hbTimer!==null) { cancel(hbTimer); hbTimer=null; }
            report(pending?'Đã ngắt; kết quả chờ gửi vẫn được giữ.':'Đã ngắt kết nối.');
        }
        function connect(secret) {
            if(running || busy) return Promise.resolve(false);
            if(typeof secret!=='string' || secret.length<32 || secret.length>512 || /[\s\x00-\x1f\x7f]/.test(secret)) return Promise.reject(new Error('Token không hợp lệ.'));
            if(pending && token!==secret) return Promise.reject(new Error('Kết quả đang chờ xác nhận; hãy dùng token cũ.'));
            token=secret; running=true; busy=true; var epoch=++generation; report('Đang kiểm tra kết nối…');
            return transport('/health',token).then(function(v) {
                if(epoch!==generation) return;
                if(!v || v.success!==true || v.protocol!==1 || v.app!=='aftereffects') throw new Error('Bridge protocol mismatch');
                if(receiptCount>=2000 || receiptOrder.length>MAX_RECEIPTS) {
                    var nextReceipts=Object.create(null);
                    receiptOrder=[];
                    if(pending) { nextReceipts[pending.id]=pending; receiptOrder.push(pending.id); }
                    receipts=nextReceipts;
                }
                receiptCount=receiptOrder.length;
                report('Đã kết nối. Đang chờ yêu cầu.');
            }).catch(function() {
                if(epoch===generation) { running=false; if(!pending) token=''; report('Không kết nối được. Kiểm tra bridge và token.'); }
            }).then(function() {
                busy=false; report(null);
                var connected=Boolean(running && epoch===generation);
                if(connected) timer=schedule(tick,500);
                return connected;
            });
        }
        function tick() {
            timer=null; if(!running || busy) return Promise.resolve(); busy=true; report(null); var epoch=generation;
            return Promise.resolve().then(function() {
                if(pending) return;
                if(receiptCount>=2000) pruneReceipts(MAX_RECEIPTS);
                return transport('/next',token).then(function(response) {
                    if(!response || !Object.prototype.hasOwnProperty.call(response,'job')) throw new Error('Invalid next response');
                    var job=response.job; if(job===null) return;
                    if(!job || typeof job.id!=='string' || !job.id || job.id.length>256) { disconnect(); throw new Error('Invalid job ID'); }
                    if(receipts[job.id]) { pending=receipts[job.id]; return; }
                    return Promise.resolve().then(function() {
                        if(epoch!==generation) return failure('cancelled','Stopped before host execution',false);
                        if(typeof job.expires_at!=='number' || !isFinite(job.expires_at) || job.expires_at<=Date.now()/1000) return failure('expired','Job expired before execution',false);
                        var hbActive=true,hbInFlight=false;
                        var hbInterval=(typeof job.lease_seconds==='number' && isFinite(job.lease_seconds) && job.lease_seconds>0)?Math.max(10,Math.min(configuredHbMs,Math.floor(job.lease_seconds*1000/3))):configuredHbMs;
                        function clearHb() {
                            hbActive=false;
                            if(hbTimer!==null) { cancel(hbTimer); hbTimer=null; }
                            if(stopHeartbeat===clearHb) stopHeartbeat=null;
                        }
                        function scheduleHb() {
                            if(!hbActive || epoch!==generation || !running) return;
                            hbTimer=schedule(sendHb,hbInterval);
                        }
                        function sendHb() {
                            hbTimer=null;
                            if(!hbActive || hbInFlight || epoch!==generation || !running) return;
                            hbInFlight=true;
                            Promise.resolve().then(function() {
                                return transport('/heartbeat',token,{id:job.id});
                            }).then(function(res) {
                                hbInFlight=false;
                                if(!hbActive || epoch!==generation || !running) return;
                                if(res && res.success===false) {
                                    var hbCode=res.error && res.error.code;
                                    if(hbCode==='unknown_job' || hbCode==='conflicting_result' || hbCode==='already_completed' || hbCode==='timeout' || res.outcome_unknown) {
                                        clearHb();
                                        return;
                                    }
                                }
                                scheduleHb();
                            }).catch(function(err) {
                                hbInFlight=false;
                                if(!hbActive || epoch!==generation || !running) return;
                                if(err && (err.status===401 || err.status===403)) {
                                    clearHb();
                                    disconnect();
                                    return;
                                }
                                scheduleHb();
                            });
                        }
                        stopHeartbeat=clearHb;
                        scheduleHb();
                        return Promise.resolve().then(function() {
                            return dispatch(job);
                        }).then(function(res) {
                            clearHb();
                            return res;
                        },function(err) {
                            clearHb();
                            throw err;
                        });
                    }).catch(function() { return failure('host_error','After Effects operation failed; inspect app before retrying',true); }).then(function(result) { remember(job,result); });
                });
            }).then(function() {
                if(epoch!==generation || !pending) return;
                return transport('/result',token,pending).then(function(ack) {
                    if(epoch!==generation) return;
                    if(ack && ack.success===true) {
                        pending=null;
                        report(ack.stale?'Kết quả trễ đã được xác nhận là cũ; tiếp tục chờ yêu cầu.':'Đã gửi kết quả. Đang chờ yêu cầu.');
                        return;
                    }
                    var code=ack && ack.error && ack.error.code;
                    if(code==='unknown_job' || code==='conflicting_result') {
                        var droppedId=pending.id;
                        pending=null;
                        delete receipts[droppedId];
                        receiptOrder=receiptOrder.filter(function(id){ return id!==droppedId; });
                        receiptCount=receiptOrder.length;
                        report(code==='unknown_job'?'Bridge không còn giữ job này; đã bỏ qua kết quả cũ và tiếp tục chờ.':'Bridge báo xung đột kết quả; đã hủy gửi lại.');
                        return;
                    }
                    throw new Error('Invalid acknowledgement');
                });
            }).catch(function(e) {
                if(epoch!==generation) return;
                if(e && e.status>=400 && e.status<500) { disconnect(); report('Bridge từ chối. Kiểm tra token; kết quả chưa gửi vẫn được giữ.'); }
                else report(pending?'Mất kết nối; chỉ gửi lại kết quả, không chạy lại.':'Chưa liên lạc được với bridge. Đang thử lại.');
            }).then(function() { busy=false; report(null); if(running && epoch===generation) timer=schedule(tick,500); });
        }
        return {connect:connect,disconnect:disconnect,tick:tick};
    }
    var api={createClient:createClient,createHost:createHost,literal:literal,request:request};
    if(typeof module!=='undefined' && module.exports) module.exports=api;
    root.AEMCPPanel=api;
}(this));
