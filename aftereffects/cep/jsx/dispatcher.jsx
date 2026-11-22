/* Only this dispatcher is callable by the panel. All arguments are data. */
var AEMCP = (function () {
    function fail(message) { throw new Error(message); }
    function own(o,k) { return Object.prototype.hasOwnProperty.call(o,k); }
    function isWindows() { return typeof $ !== 'undefined' && typeof $.os === 'string' && /windows/i.test($.os); }
    function boolArg(v,name) { if (typeof v !== 'boolean') fail(name + ' must be boolean'); return v; }
    function number(v,name,min,max,integer) {
        if (typeof v !== 'number' || !isFinite(v) || v < min || v > max || (integer && Math.floor(v) !== v)) fail('Invalid ' + name);
        return v;
    }
    function text(v,name,maxLen) {
        var limit = maxLen || 32768;
        if (typeof v !== 'string' || !v.length || v.length > limit || !/\S/.test(v) || /[\x00-\x1f\x7f]/.test(v)) fail('Invalid ' + name);
        return v;
    }
    function multilineText(v,name,allowEmpty) {
        if (typeof v !== 'string' || v.length > 32768 || /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(v)) fail('Invalid ' + name);
        if (!allowEmpty && (!v.length || !/\S/.test(v))) fail('Invalid ' + name);
        return v;
    }
    function filePath(v) {
        text(v,'path');
        if (!/^(?:[A-Za-z]:[\\/]|\/)/.test(v) || /^[/\\]{2}/.test(v)) fail('Absolute local path required');
        if (isWindows() || /^[A-Za-z]:/.test(v)) {
            var rest = /^[A-Za-z]:/.test(v) ? v.slice(2) : v;
            if (/:/.test(rest)) fail('Alternate data stream colons are forbidden');
            var parts = rest.split(/[\\/]+/), i, seg, clean, stem;
            for (i = 0; i < parts.length; i++) {
                seg = parts[i];
                if (!seg) continue;
                clean = seg.replace(/[\s.]+$/, '');
                stem = clean.split('.')[0].replace(/[\s.]+$/, '').toUpperCase();
                if (/^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$/.test(stem)) fail('Reserved Windows device name in path');
            }
        }
        return new File(v);
    }
    function normFsName(p) {
        var s = String(p).replace(/\\/g, '/');
        if (isWindows() || /^[A-Za-z]:\//.test(s)) s = s.toLowerCase();
        return s;
    }
    function project() { if (!app.project) fail('No project is open'); return app.project; }
    function item(id,comp) {
        number(id,'item ID',1,2147483647,true); var p=project(), i, found;
        for(i=1;i<=p.numItems;i++) { found=p.item(i); if(found.id===id) { if(comp && !(found instanceof CompItem)) fail('Item is not a composition'); return found; } }
        fail('Project item ID not found');
    }
    function info(i) { return {id:i.id,name:i.name,type:i instanceof CompItem?'composition':i instanceof FootageItem?'footage':'folder'}; }
    function args(a,required,optional) {
        if (!a || typeof a !== 'object' || a instanceof Array) fail('Arguments must be an object');
        var k,i; for(i=0;i<required.length;i++) if(!own(a,required[i])) fail('Missing '+required[i]);
        for(k in a) if(own(a,k)) { var ok=false; for(i=0;i<required.length;i++) if(k===required[i]) ok=true; for(i=0;i<optional.length;i++) if(k===optional[i]) ok=true; if(!ok) fail('Unknown argument '+k); }
    }
    function colorRgb(v,name) {
        if (!(v instanceof Array) || v.length !== 3) fail(name + ' must be a 3-element RGB array');
        var i; for (i = 0; i < 3; i++) number(v[i], name, 0, 1);
        return v;
    }
    function numVec(v,name,minLen,maxLen,low,high) {
        if (!(v instanceof Array) || v.length < minLen || v.length > maxLen) fail('Invalid ' + name);
        var i; for (i = 0; i < v.length; i++) number(v[i], name, low, high);
        return v;
    }
    function copyStringArray(arr) {
        var out = [], i;
        if (!arr) return out;
        for (i = 0; i < arr.length; i++) out.push(String(arr[i]));
        return out;
    }
    function validatePropertyValue(v,name) {
        if (typeof v === 'boolean') return v;
        if (typeof v === 'number') return number(v, name, -1000000, 1000000);
        if (v instanceof Array && v.length >= 1 && v.length <= 4) {
            var i; for (i = 0; i < v.length; i++) number(v[i], name, -1000000, 1000000);
            return v;
        }
        fail('Invalid ' + name);
    }
    function resolveProperty(layer, pathArr, requireVary) {
        if (!(pathArr instanceof Array) || pathArr.length < 1 || pathArr.length > 16) fail('Invalid property_path');
        var cur = layer, i, seg;
        for (i = 0; i < pathArr.length; i++) {
            seg = text(pathArr[i], 'property_path', 255);
            if (!cur || typeof cur.property !== 'function') fail('Property path segment not found: ' + seg);
            cur = cur.property(seg);
            if (!cur) fail('Property not found: ' + seg);
        }
        if (typeof PropertyType !== 'undefined' && cur.propertyType !== undefined && cur.propertyType !== PropertyType.PROPERTY) {
            fail('Target is a property group, not a settable property');
        }
        if (requireVary) {
            if (cur.dimensionsSeparated) fail('Separated dimensions property is unsupported');
            if (cur.canVaryOverTime === false) fail('Property cannot be keyframed');
        }
        return cur;
    }
    function coerceKeyframeValue(prop, layer, val) {
        var curVal = prop.value;
        var pvt = prop.propertyValueType;
        if (typeof PropertyValueType !== 'undefined' && pvt !== undefined) {
            if (pvt === PropertyValueType.OneD || pvt === PropertyValueType.NO_VALUE) {
                if (typeof val !== 'number' && typeof val !== 'boolean') fail('Scalar property requires a numeric or boolean value');
                return val;
            }
            if (pvt === PropertyValueType.TwoD || pvt === PropertyValueType.TwoD_SPATIAL) {
                return numVec(val, 'value', 2, 2, -1000000, 1000000);
            }
            if (pvt === PropertyValueType.ThreeD || pvt === PropertyValueType.ThreeD_SPATIAL) {
                if (val instanceof Array && val.length === 2 && !layer.threeDLayer && curVal instanceof Array && curVal.length === 3) {
                    numVec(val, 'value', 2, 2, -1000000, 1000000);
                    return [val[0], val[1], typeof curVal[2] === 'number' ? curVal[2] : 0];
                }
                return numVec(val, 'value', 3, 3, -1000000, 1000000);
            }
            if (pvt === PropertyValueType.COLOR) {
                if (val instanceof Array && val.length === 3) {
                    numVec(val, 'value', 3, 3, 0, 1);
                    return [val[0], val[1], val[2], 1];
                }
                return numVec(val, 'value', 4, 4, 0, 1);
            }
        }
        if (curVal instanceof Array) {
            if (val instanceof Array && val.length === 2 && !layer.threeDLayer && curVal.length === 3) {
                numVec(val, 'value', 2, 2, -1000000, 1000000);
                return [val[0], val[1], typeof curVal[2] === 'number' ? curVal[2] : 0];
            }
            return numVec(val, 'value', curVal.length, curVal.length, -1000000, 1000000);
        }
        if (typeof val !== 'number' && typeof val !== 'boolean') fail('Property value type mismatch');
        return val;
    }
    function resolveJustification(name) {
        if (typeof ParagraphJustification === 'undefined') fail('ParagraphJustification enum is unavailable');
        var map = {
            left: ParagraphJustification.LEFT_JUSTIFY,
            center: ParagraphJustification.CENTER_JUSTIFY,
            right: ParagraphJustification.RIGHT_JUSTIFY,
            full_left: ParagraphJustification.FULL_JUSTIFY_LASTLINE_LEFT,
            full_center: ParagraphJustification.FULL_JUSTIFY_LASTLINE_CENTER,
            full_right: ParagraphJustification.FULL_JUSTIFY_LASTLINE_RIGHT,
            full: ParagraphJustification.FULL_JUSTIFY_LASTLINE_FULL
        };
        if (!own(map, name)) fail('Unsupported justification: ' + name);
        return map[name];
    }
    function resolveBlendingMode(name) {
        if (typeof BlendingMode === 'undefined') fail('BlendingMode enum is unavailable');
        var map = {
            normal: BlendingMode.NORMAL,
            dissolve: BlendingMode.DISSOLVE,
            darken: BlendingMode.DARKEN,
            multiply: BlendingMode.MULTIPLY,
            color_burn: BlendingMode.COLOR_BURN,
            classic_color_burn: BlendingMode.CLASSIC_COLOR_BURN,
            linear_burn: BlendingMode.LINEAR_BURN,
            darker_color: BlendingMode.DARKER_COLOR,
            add: BlendingMode.ADD,
            lighten: BlendingMode.LIGHTEN,
            screen: BlendingMode.SCREEN,
            color_dodge: BlendingMode.COLOR_DODGE,
            classic_color_dodge: BlendingMode.CLASSIC_COLOR_DODGE,
            linear_dodge: BlendingMode.LINEAR_DODGE,
            lighter_color: BlendingMode.LIGHTER_COLOR,
            overlay: BlendingMode.OVERLAY,
            soft_light: BlendingMode.SOFT_LIGHT,
            hard_light: BlendingMode.HARD_LIGHT,
            linear_light: BlendingMode.LINEAR_LIGHT,
            vivid_light: BlendingMode.VIVID_LIGHT,
            pin_light: BlendingMode.PIN_LIGHT,
            hard_mix: BlendingMode.HARD_MIX,
            difference: BlendingMode.DIFFERENCE,
            classic_difference: BlendingMode.CLASSIC_DIFFERENCE,
            exclusion: BlendingMode.EXCLUSION,
            subtract: BlendingMode.SUBTRACT,
            divide: BlendingMode.DIVIDE,
            hue: BlendingMode.HUE,
            saturation: BlendingMode.SATURATION,
            color: BlendingMode.COLOR,
            luminosity: BlendingMode.LUMINOSITY,
            stencil_alpha: BlendingMode.STENCIL_ALPHA,
            stencil_luma: BlendingMode.STENCIL_LUMA,
            silhouette_alpha: BlendingMode.SILHOUETTE_ALPHA,
            silhouette_luma: BlendingMode.SILHOUETTE_LUMA,
            alpha_add: BlendingMode.ALPHA_ADD,
            luminescent_premul: BlendingMode.LUMINESCENT_PREMUL
        };
        if (!own(map, name) || map[name] === undefined) fail('Unsupported blending_mode: ' + name);
        return map[name];
    }
    function blendingModeName(val) {
        if (val === undefined || val === null || typeof BlendingMode === 'undefined') return null;
        var names = {
            normal: BlendingMode.NORMAL,
            dissolve: BlendingMode.DISSOLVE,
            darken: BlendingMode.DARKEN,
            multiply: BlendingMode.MULTIPLY,
            color_burn: BlendingMode.COLOR_BURN,
            classic_color_burn: BlendingMode.CLASSIC_COLOR_BURN,
            linear_burn: BlendingMode.LINEAR_BURN,
            darker_color: BlendingMode.DARKER_COLOR,
            add: BlendingMode.ADD,
            lighten: BlendingMode.LIGHTEN,
            screen: BlendingMode.SCREEN,
            color_dodge: BlendingMode.COLOR_DODGE,
            classic_color_dodge: BlendingMode.CLASSIC_COLOR_DODGE,
            linear_dodge: BlendingMode.LINEAR_DODGE,
            lighter_color: BlendingMode.LIGHTER_COLOR,
            overlay: BlendingMode.OVERLAY,
            soft_light: BlendingMode.SOFT_LIGHT,
            hard_light: BlendingMode.HARD_LIGHT,
            linear_light: BlendingMode.LINEAR_LIGHT,
            vivid_light: BlendingMode.VIVID_LIGHT,
            pin_light: BlendingMode.PIN_LIGHT,
            hard_mix: BlendingMode.HARD_MIX,
            difference: BlendingMode.DIFFERENCE,
            classic_difference: BlendingMode.CLASSIC_DIFFERENCE,
            exclusion: BlendingMode.EXCLUSION,
            subtract: BlendingMode.SUBTRACT,
            divide: BlendingMode.DIVIDE,
            hue: BlendingMode.HUE,
            saturation: BlendingMode.SATURATION,
            color: BlendingMode.COLOR,
            luminosity: BlendingMode.LUMINOSITY,
            stencil_alpha: BlendingMode.STENCIL_ALPHA,
            stencil_luma: BlendingMode.STENCIL_LUMA,
            silhouette_alpha: BlendingMode.SILHOUETTE_ALPHA,
            silhouette_luma: BlendingMode.SILHOUETTE_LUMA,
            alpha_add: BlendingMode.ALPHA_ADD,
            luminescent_premul: BlendingMode.LUMINESCENT_PREMUL
        };
        var k;
        for (k in names) if (own(names, k) && names[k] === val) return k;
        return String(val);
    }
    function detectLayerType(l) {
        if (typeof TextLayer !== 'undefined' && l instanceof TextLayer) return 'text';
        if (typeof ShapeLayer !== 'undefined' && l instanceof ShapeLayer) return 'shape';
        if (typeof CameraLayer !== 'undefined' && l instanceof CameraLayer) return 'camera';
        if (typeof LightLayer !== 'undefined' && l instanceof LightLayer) return 'light';
        return 'av';
    }
    function readFormatString(settings) {
        if (!settings || typeof settings !== 'object') return null;
        var keys = ['Format', 'Formato', 'Formát', '形式', 'フォーマット', 'Формат'], i, k;
        for (i = 0; i < keys.length; i++) {
            if (own(settings, keys[i]) && typeof settings[keys[i]] === 'string') return settings[keys[i]];
        }
        for (k in settings) {
            if (own(settings, k) && /format/i.test(k) && typeof settings[k] === 'string') return settings[k];
        }
        return null;
    }
    var touched=false;
    function touch() { touched=true; }
    var operations = {
        session_info:function(a) { args(a,[],[]); return {application:'After Effects',version:app.version,project_open:!!app.project}; },
        project_info:function(a) {
            args(a,[],[]); var p=project(), items=[],i,layers,j,c;
            if(p.numItems>1000) fail('Project contains more than 1000 items; inspection limit exceeded');
            var totalLayers=0;
            for(i=1;i<=p.numItems;i++) { c=p.item(i); if(c instanceof CompItem) { totalLayers+=c.numLayers; if(totalLayers>3000) fail('Project contains more than 3000 layers; inspection limit exceeded'); } var record=info(c); if(c instanceof CompItem) { layers=[]; for(j=1;j<=c.numLayers;j++) layers.push({index:j,name:c.layer(j).name,source_id:c.layer(j).source?c.layer(j).source.id:null}); record.layers=layers; record.width=c.width; record.height=c.height; record.duration=c.duration; record.frame_rate=c.frameRate; } items.push(record); }
            return {path:p.file?p.file.fsName:null,num_items:p.numItems,items:items};
        },
        create_comp:function(a) {
            args(a,['name','width','height','pixel_aspect','duration','frame_rate'],[]); text(a.name,'name'); number(a.width,'width',4,30000,true); number(a.height,'height',4,30000,true); number(a.pixel_aspect,'pixel_aspect',0.01,100); number(a.duration,'duration',0.001,10800); number(a.frame_rate,'frame_rate',1,99);
            var p=project(); touch(); return info(p.items.addComp(a.name,a.width,a.height,a.pixel_aspect,a.duration,a.frame_rate));
        },
        import_media:function(a) { args(a,['path'],[]); var f=filePath(a.path); if(!f.exists) fail('Media file does not exist'); var options=new ImportOptions(f); options.sequence=false; var p=project(); touch(); return info(p.importFile(options)); },
        add_layer:function(a) { args(a,['comp_id','item_id'],[]); var c=item(a.comp_id,true), source=item(a.item_id,false); if(!(source instanceof AVItem)) fail('Layer source must be footage or composition'); if(source===c) fail('Cannot add composition to itself'); touch(); var layer=c.layers.add(source); return {comp_id:c.id,layer_index:layer.index,name:layer.name}; },
        set_layer_transform:function(a) {
            args(a,['comp_id','layer_index'],['position','scale','rotation','opacity']); var c=item(a.comp_id,true); number(a.layer_index,'layer_index',1,c.numLayers,true); var l=c.layer(a.layer_index), t=l.property('ADBE Transform Group'), changes=[], keys=['position','scale','rotation','opacity'], names=['ADBE Position','ADBE Scale','ADBE Rotate Z','ADBE Opacity'],i,j,p,v;
            if(l.locked) fail('Layer is locked');
            for(i=0;i<keys.length;i++) if(own(a,keys[i])) {
                p=t.property(names[i]); v=a[keys[i]]; if(!p || p.expressionEnabled || p.numKeys>0 || p.dimensionsSeparated) fail('Animated, expression, or separated transform unsupported');
                if(i<2) { if(!(v instanceof Array) || v.length!==p.value.length) fail('Transform dimensions must match layer'); for(j=0;j<v.length;j++) number(v[j],keys[i],-1000000,1000000); }
                else number(v,keys[i],i===3?0:-1000000,i===3?100:1000000);
                changes.push({property:p,value:v});
            }
            if(!changes.length) fail('Provide at least one transform');
            touch(); for(i=0;i<changes.length;i++) changes[i].property.setValue(changes[i].value);
            var out={comp_id:c.id,layer_index:l.index}; for(i=0;i<keys.length;i++) if(own(a,keys[i])) out[keys[i]]=t.property(names[i]).value; return out;
        },
        save_project:function(a) { args(a,['path'],['overwrite']); if(own(a,'overwrite') && typeof a.overwrite!=='boolean') fail('overwrite must be boolean'); var f=filePath(a.path); if(!/\.aep$/i.test(f.name)) fail('Project path must end in .aep'); if(!f.parent.exists) fail('Parent directory does not exist'); if(f.exists && a.overwrite!==true) fail('Output exists; overwrite is disabled'); var p=project(); touch(); p.save(f); f=new File(f.fsName); if(!f.exists || f.length<=0) fail('Save did not create a nonempty project file'); return {path:f.fsName,saved:true}; },
        render_comp:function(a) {
            args(a,['comp_id','output_path'],['output_module_template']); var c=item(a.comp_id,true), f=filePath(a.output_path), q=project().renderQueue, saved=[],rq=null,i,om,status,actual;
            if(q.rendering) fail('Render queue is busy');
            if(!f.parent.exists) fail('Output directory does not exist');
            if(!/\.(mov|avi|mp4|mxf)$/i.test(f.name)) fail('Only single-file mov/avi/mp4/mxf output is supported');
            if(f.exists) fail('Output exists; render never overwrites files');
            if(own(a,'output_module_template')) text(a.output_module_template,'output_module_template');
            try {
                for(i=1;i<=q.numItems;i++) saved.push({item:q.item(i),render:q.item(i).render});
                touch(); rq=q.items.add(c); om=rq.outputModule(1);
                if(own(a,'output_module_template')) { var templates=om.templates,found=false; for(i=0;i<templates.length;i++) if(templates[i]===a.output_module_template) found=true; if(!found) fail('Output module template not found'); om.applyTemplate(a.output_module_template); }
                if(typeof om.getSettings!=='function' || typeof GetSettingsFormat==='undefined') fail('Cannot verify output module format on this AE version');
                var settings=om.getSettings(GetSettingsFormat.STRING), format=readFormatString(settings);
                if(!format) fail('Cannot verify output module format on this AE version');
                if(/sequence|sequenz|séquence|secuencia|シーケンス|png|jpe?g|tiff?|tga|targa|exr|openexr|dpx|psd|photoshop|bmp|iff|cineon|sgi|radiance|aiff?|wav|wave|mp3|aac|flac|ogg|audio/i.test(format)) {
                    fail('Unsupported output format; choose a single-file movie template');
                }
                if(!/quicktime|avi|video\s*for\s*windows|h\.?264|h\.?265|hevc|mp4|mpeg-?4|mxf/i.test(format)) {
                    fail('Unsupported output format; choose a single-file movie template');
                }
                om.file=f; actual=om.file;
                if(!actual || normFsName(actual.fsName)!==normFsName(f.fsName) || /\[#|#\]/.test(actual.name || '')) fail('Output module changed requested filename; choose matching template and extension');
                if(actual.exists) fail('Output exists; render never overwrites files');
                for(i=0;i<saved.length;i++) if(saved[i].render) saved[i].item.render=false;
                rq.render=true; q.render(); status=rq.status;
                if(status!==RQItemStatus.DONE) fail('Render did not finish successfully');
                actual=new File(f.fsName); if(!actual.exists || actual.length<=0) fail('Render finished without a nonempty file at the requested path');
                return {comp_id:c.id,output_path:actual.fsName,bytes:actual.length,rendered:true};
            } finally {
                try { if(rq) rq.remove(); }
                finally { for(i=0;i<saved.length;i++) if(saved[i].item.render!==saved[i].render) saved[i].item.render=saved[i].render; }
            }
        },
        export_frame:function(a) {
            args(a,['comp_id','output_path'],['time_seconds','overwrite']);
            var c=item(a.comp_id,true), f=filePath(a.output_path);
            if(!/\.png$/i.test(f.name)) fail('export_frame only supports .png output');
            if(!f.parent || !f.parent.exists) fail('Output directory does not exist');
            var overwrite=own(a,'overwrite') ? boolArg(a.overwrite,'overwrite') : false;
            var t=own(a,'time_seconds') ? number(a.time_seconds,'time_seconds',0,10800) : 0;
            if(t>c.duration) fail('time_seconds exceeds composition duration');
            if(typeof c.saveFrameToPng!=='function') fail('After Effects host does not support saveFrameToPng');
            if(f.exists) {
                if(!overwrite) fail('Output exists; overwrite is disabled');
                touch();
                if(!f.remove()) fail('Cannot remove existing output file');
            }
            touch();
            c.saveFrameToPng(t,f);
            var prevSize=-1, stable=0, tries=0, outFile=new File(f.fsName);
            while(tries<200) {
                if(outFile.exists && outFile.length>0) {
                    if(outFile.length===prevSize) { stable++; if(stable>=1) break; }
                    else { prevSize=outFile.length; stable=0; }
                }
                tries++;
                if(typeof $!=='undefined' && typeof $.sleep==='function') $.sleep(50);
                else if(tries>=3) break;
                outFile=new File(f.fsName);
            }
            if(!outFile.exists || outFile.length<=0) fail('export_frame finished without a nonempty PNG file');
            return {comp_id:c.id,time_seconds:t,output_path:outFile.fsName,bytes:outFile.length,format:'png',verified:true};
        },
        get_comp_info:function(a) {
            args(a,['comp_id'],['include_effects','include_keyframes']);
            var incEffects=own(a,'include_effects') ? boolArg(a.include_effects,'include_effects') : true;
            var incKeys=own(a,'include_keyframes') ? boolArg(a.include_keyframes,'include_keyframes') : false;
            var c=item(a.comp_id,true);
            if(c.numLayers>1000) fail('Composition contains more than 1000 layers; inspection limit exceeded');
            var layers=[], j, l, tGroup, tMap, tKeys, k, p, tObj, rec, kList, ki, parade, effects, eIdx, eff, textGroup, textProp, doc;
            tKeys=['anchor_point','position','scale','rotation','opacity'];
            tMap=['ADBE Anchor Point','ADBE Position','ADBE Scale','ADBE Rotate Z','ADBE Opacity'];
            for(j=1;j<=c.numLayers;j++) {
                l=c.layer(j);
                tObj={};
                tGroup=l.property('ADBE Transform Group');
                if(tGroup) {
                    for(k=0;k<tKeys.length;k++) {
                        p=tGroup.property(tMap[k]);
                        if(p) {
                            var entry={value:p.value,num_keys:p.numKeys||0,expression_enabled:!!p.expressionEnabled,dimensions_separated:!!p.dimensionsSeparated};
                            if(incKeys && p.numKeys>0 && typeof p.keyTime==='function' && typeof p.keyValue==='function') {
                                kList=[];
                                for(ki=1;ki<=p.numKeys;ki++) kList.push({index:ki,time:p.keyTime(ki),value:p.keyValue(ki)});
                                entry.keyframes=kList;
                            }
                            tObj[tKeys[k]]=entry;
                        }
                    }
                }
                rec={
                    index:l.index,
                    name:l.name,
                    layer_type:detectLayerType(l),
                    source_id:l.source?l.source.id:null,
                    enabled:!!l.enabled,
                    solo:!!l.solo,
                    shy:!!l.shy,
                    locked:!!l.locked,
                    three_d:!!l.threeDLayer,
                    start_time:l.startTime,
                    in_point:l.inPoint,
                    out_point:l.outPoint,
                    parent_index:l.parent?l.parent.index:null,
                    blending_mode:blendingModeName(l.blendingMode),
                    transform:tObj
                };
                if(rec.layer_type==='text') {
                    textGroup=l.property('ADBE Text Properties');
                    textProp=textGroup ? textGroup.property('ADBE Text Document') : null;
                    if(textProp && textProp.value) {
                        doc=textProp.value;
                        rec.text={text:doc.text,font:doc.font||null,font_size:doc.fontSize||null,fill_color:(doc.applyFill===false?null:(doc.fillColor||null))};
                    }
                }
                if(incEffects) {
                    parade=l.property('ADBE Effect Parade');
                    effects=[];
                    if(parade && parade.numProperties) {
                        for(eIdx=1;eIdx<=parade.numProperties;eIdx++) {
                            eff=parade.property(eIdx);
                            if(eff) effects.push({index:eIdx,name:eff.name,match_name:eff.matchName||null,enabled:eff.enabled!==false,num_properties:eff.numProperties||0});
                        }
                    }
                    rec.effects=effects;
                }
                layers.push(rec);
            }
            return {
                id:c.id,
                name:c.name,
                width:c.width,
                height:c.height,
                pixel_aspect:c.pixelAspect!==undefined?c.pixelAspect:1,
                duration:c.duration,
                frame_rate:c.frameRate,
                work_area_start:c.workAreaStart!==undefined?c.workAreaStart:0,
                work_area_duration:c.workAreaDuration!==undefined?c.workAreaDuration:c.duration,
                bg_color:c.bgColor||null,
                num_layers:c.numLayers,
                layers:layers
            };
        },
        add_text_layer:function(a) {
            args(a,['comp_id','text'],['name','font','font_size','color','justification','box_size','start_time','duration','position']);
            var c=item(a.comp_id,true);
            var content=multilineText(a.text,'text',false).replace(/\r\n/g,'\r').replace(/\n/g,'\r');
            if(own(a,'name')) text(a.name,'name',255);
            if(own(a,'font')) text(a.font,'font',255);
            if(own(a,'font_size')) number(a.font_size,'font_size',0.1,1296);
            if(own(a,'color')) colorRgb(a.color,'color');
            var justVal=own(a,'justification') ? resolveJustification(a.justification) : null;
            if(own(a,'box_size')) numVec(a.box_size,'box_size',2,2,1,30000);
            if(own(a,'start_time')) number(a.start_time,'start_time',-10800,10800);
            if(own(a,'duration')) number(a.duration,'duration',0.001,10800);
            if(own(a,'position')) numVec(a.position,'position',2,3,-1000000,1000000);
            touch();
            var layer=own(a,'box_size') ? c.layers.addBoxText(a.box_size,content) : c.layers.addText(content);
            if(own(a,'name')) layer.name=a.name;
            if(own(a,'font') || own(a,'font_size') || own(a,'color') || own(a,'justification')) {
                var tp=layer.property('ADBE Text Properties').property('ADBE Text Document');
                var doc=tp.value;
                doc.text=content;
                if(own(a,'font')) doc.font=a.font;
                if(own(a,'font_size')) doc.fontSize=a.font_size;
                if(own(a,'color')) doc.fillColor=a.color;
                if(own(a,'justification')) doc.justification=justVal;
                tp.setValue(doc);
            }
            if(own(a,'start_time')) layer.startTime=a.start_time;
            if(own(a,'duration')) layer.outPoint=layer.inPoint+a.duration;
            if(own(a,'position')) {
                var posProp=layer.property('ADBE Transform Group').property('ADBE Position');
                var posVal=a.position;
                if(posVal.length===2 && !layer.threeDLayer && posProp.value instanceof Array && posProp.value.length===3) {
                    posVal=[posVal[0],posVal[1],typeof posProp.value[2]==='number'?posProp.value[2]:0];
                } else if(posProp.value instanceof Array && posVal.length!==posProp.value.length) {
                    fail('Transform dimensions must match layer');
                }
                posProp.setValue(posVal);
            }
            return {comp_id:c.id,layer_index:layer.index,name:layer.name,layer_type:'text'};
        },
        add_solid_layer:function(a) {
            args(a,['comp_id','name','color'],['width','height','pixel_aspect','duration']);
            var c=item(a.comp_id,true);
            text(a.name,'name',255);
            colorRgb(a.color,'color');
            var w=own(a,'width') ? number(a.width,'width',4,30000,true) : c.width;
            var h=own(a,'height') ? number(a.height,'height',4,30000,true) : c.height;
            var pa=own(a,'pixel_aspect') ? number(a.pixel_aspect,'pixel_aspect',0.01,100) : (c.pixelAspect!==undefined?c.pixelAspect:1);
            var dur=own(a,'duration') ? number(a.duration,'duration',0.001,10800) : c.duration;
            touch();
            var layer=c.layers.addSolid(a.color,a.name,w,h,pa,dur);
            return {comp_id:c.id,layer_index:layer.index,name:layer.name,source_id:layer.source?layer.source.id:null,width:w,height:h,duration:dur};
        },
        update_layer:function(a) {
            args(a,['comp_id','layer_index'],['name','enabled','locked','shy','solo','three_d','start_time','in_point','out_point','parent_index','move_before','move_after','blending_mode','position','scale','rotation','opacity','text','font_size','fill_color']);
            var optKeys=['name','enabled','locked','shy','solo','three_d','start_time','in_point','out_point','parent_index','move_before','move_after','blending_mode','position','scale','rotation','opacity','text','font_size','fill_color'];
            var hasOpt=false, i, k;
            for(i=0;i<optKeys.length;i++) if(own(a,optKeys[i])) { hasOpt=true; break; }
            if(!hasOpt) fail('Provide at least one layer field to update');
            var c=item(a.comp_id,true);
            number(a.layer_index,'layer_index',1,c.numLayers,true);
            var l=c.layer(a.layer_index);
            if(l.locked && (!own(a,'locked') || a.locked!==false)) fail('Layer is locked');
            if(own(a,'name')) text(a.name,'name',255);
            var boolKeys=['enabled','locked','shy','solo','three_d'];
            for(i=0;i<boolKeys.length;i++) if(own(a,boolKeys[i])) boolArg(a[boolKeys[i]],boolKeys[i]);
            if(own(a,'start_time')) number(a.start_time,'start_time',-10800,10800);
            if(own(a,'in_point')) number(a.in_point,'in_point',-10800,10800);
            if(own(a,'out_point')) number(a.out_point,'out_point',-10800,10800);
            var timeShift=own(a,'start_time') ? (a.start_time-l.startTime) : 0;
            var newIn=own(a,'in_point') ? a.in_point : (l.inPoint+timeShift);
            var newOut=own(a,'out_point') ? a.out_point : (l.outPoint+timeShift);
            if(newOut<=newIn) fail('out_point must be greater than in_point');
            if(own(a,'move_before') && own(a,'move_after')) fail('move_before and move_after are mutually exclusive');
            if(own(a,'move_before')) { number(a.move_before,'move_before',1,c.numLayers,true); if(a.move_before===a.layer_index) fail('Cannot move layer before itself'); }
            if(own(a,'move_after')) { number(a.move_after,'move_after',1,c.numLayers,true); if(a.move_after===a.layer_index) fail('Cannot move layer after itself'); }
            if(own(a,'parent_index')) {
                number(a.parent_index,'parent_index',0,c.numLayers,true);
                if(a.parent_index===a.layer_index) fail('parent_index cannot reference the layer itself');
                if(a.parent_index>0) {
                    var anc=c.layer(a.parent_index);
                    while(anc) { if(anc===l) fail('Circular parent relationship is forbidden'); anc=anc.parent; }
                }
            }
            var blendEnum=null;
            if(own(a,'blending_mode')) {
                if(l.blendingMode===undefined && !(typeof AVLayer!=='undefined' && l instanceof AVLayer)) fail('blending_mode is not supported on this layer type');
                blendEnum=resolveBlendingMode(a.blending_mode);
            }
            var t=l.property('ADBE Transform Group'), tChanges=[], tKeys=['position','scale','rotation','opacity'], tNames=['ADBE Position','ADBE Scale','ADBE Rotate Z','ADBE Opacity'], p, v, j;
            var target3D=own(a,'three_d') ? a.three_d : !!l.threeDLayer;
            for(i=0;i<tKeys.length;i++) if(own(a,tKeys[i])) {
                p=t.property(tNames[i]); v=a[tKeys[i]];
                if(!p || p.expressionEnabled || p.numKeys>0 || p.dimensionsSeparated) fail('Animated, expression, or separated transform unsupported');
                if(i<2) {
                    numVec(v,tKeys[i],2,3,-1000000,1000000);
                    var expectedLen=(own(a,'three_d') ? (target3D?3:2) : (p.value instanceof Array ? p.value.length : 2));
                    if(v.length===2 && !target3D && p.value instanceof Array && p.value.length===3) {
                        v=[v[0],v[1],typeof p.value[2]==='number'?p.value[2]:0];
                    } else if(v.length!==expectedLen) {
                        fail('Transform dimensions must match layer');
                    }
                } else {
                    number(v,tKeys[i],i===3?0:-1000000,i===3?100:1000000);
                }
                tChanges.push({property:p,value:v});
            }
            var textProp=null;
            if(own(a,'text') || own(a,'font_size') || own(a,'fill_color')) {
                var tg=l.property('ADBE Text Properties');
                textProp=tg ? tg.property('ADBE Text Document') : null;
                if(!textProp) fail('Text properties are only supported on text layers');
                if(own(a,'text')) multilineText(a.text,'text',false);
                if(own(a,'font_size')) number(a.font_size,'font_size',0.1,1296);
                if(own(a,'fill_color')) colorRgb(a.fill_color,'fill_color');
            }
            touch();
            if(own(a,'locked') && a.locked===false) l.locked=false;
            if(own(a,'name')) l.name=a.name;
            if(own(a,'enabled')) l.enabled=a.enabled;
            if(own(a,'shy')) l.shy=a.shy;
            if(own(a,'solo')) l.solo=a.solo;
            if(own(a,'three_d')) l.threeDLayer=a.three_d;
            if(own(a,'start_time')) l.startTime=a.start_time;
            if(own(a,'in_point') || own(a,'out_point')) {
                if(newIn>=l.outPoint) {
                    if(own(a,'out_point')) l.outPoint=newOut;
                    if(own(a,'in_point')) l.inPoint=newIn;
                } else {
                    if(own(a,'in_point')) l.inPoint=newIn;
                    if(own(a,'out_point')) l.outPoint=newOut;
                }
            }
            if(own(a,'parent_index')) l.parent=(a.parent_index===0 ? null : c.layer(a.parent_index));
            if(blendEnum!==null) l.blendingMode=blendEnum;
            for(i=0;i<tChanges.length;i++) tChanges[i].property.setValue(tChanges[i].value);
            if(textProp) {
                var doc=textProp.value;
                if(own(a,'text')) doc.text=a.text.replace(/\r\n/g,'\r').replace(/\n/g,'\r');
                if(own(a,'font_size')) doc.fontSize=a.font_size;
                if(own(a,'fill_color')) doc.fillColor=a.fill_color;
                textProp.setValue(doc);
            }
            if(own(a,'move_before')) l.moveBefore(c.layer(a.move_before));
            if(own(a,'move_after')) l.moveAfter(c.layer(a.move_after));
            if(own(a,'locked') && a.locked===true) l.locked=true;
            return {comp_id:c.id,layer_index:l.index,name:l.name,locked:!!l.locked,enabled:!!l.enabled};
        },
        delete_layer:function(a) {
            args(a,['comp_id','layer_index'],['force']);
            var c=item(a.comp_id,true);
            number(a.layer_index,'layer_index',1,c.numLayers,true);
            var force=own(a,'force') ? boolArg(a.force,'force') : false;
            var l=c.layer(a.layer_index);
            if(l.locked && !force) fail('Layer is locked');
            var deletedName=l.name;
            touch();
            if(l.locked && force) l.locked=false;
            l.remove();
            return {comp_id:c.id,deleted_index:a.layer_index,deleted_name:deletedName,remaining_layers:c.numLayers};
        },
        set_keyframe:function(a) {
            args(a,['comp_id','layer_index','property_path','time_seconds','value'],['interpolation']);
            var c=item(a.comp_id,true);
            number(a.layer_index,'layer_index',1,c.numLayers,true);
            var l=c.layer(a.layer_index);
            if(l.locked) fail('Layer is locked');
            var prop=resolveProperty(l,a.property_path,true);
            var t=number(a.time_seconds,'time_seconds',0,10800);
            var val=coerceKeyframeValue(prop,l,a.value);
            var interpEnum=null;
            if(own(a,'interpolation')) {
                if(typeof KeyframeInterpolationType==='undefined') fail('KeyframeInterpolationType enum is unavailable');
                if(a.interpolation==='linear') interpEnum=KeyframeInterpolationType.LINEAR;
                else if(a.interpolation==='bezier') interpEnum=KeyframeInterpolationType.BEZIER;
                else if(a.interpolation==='hold') interpEnum=KeyframeInterpolationType.HOLD;
                else fail('Unsupported interpolation: ' + a.interpolation);
            }
            touch();
            prop.setValueAtTime(t,val);
            var keyIdx=(typeof prop.nearestKeyIndex==='function') ? prop.nearestKeyIndex(t) : null;
            if(interpEnum!==null && keyIdx && typeof prop.setInterpolationTypeAtKey==='function') {
                prop.setInterpolationTypeAtKey(keyIdx,interpEnum);
            }
            return {comp_id:c.id,layer_index:l.index,property_name:prop.name,time_seconds:t,num_keys:prop.numKeys,key_index:keyIdx};
        },
        set_expression:function(a) {
            args(a,['comp_id','layer_index','property_path','expression'],['enabled']);
            var c=item(a.comp_id,true);
            number(a.layer_index,'layer_index',1,c.numLayers,true);
            var l=c.layer(a.layer_index);
            if(l.locked) fail('Layer is locked');
            var expr=multilineText(a.expression,'expression',true);
            var enabled=own(a,'enabled') ? boolArg(a.enabled,'enabled') : true;
            var prop=resolveProperty(l,a.property_path,false);
            if(prop.canSetExpression===false) fail('Property does not support expressions');
            var prevExpr=prop.expression || '', prevEnabled=!!prop.expressionEnabled;
            touch();
            prop.expression=expr;
            prop.expressionEnabled=(expr==='') ? false : enabled;
            if(prop.expressionError) {
                var errMsg=String(prop.expressionError);
                prop.expression=prevExpr;
                prop.expressionEnabled=prevEnabled;
                fail('Expression error: ' + errMsg);
            }
            return {comp_id:c.id,layer_index:l.index,property_name:prop.name,expression_enabled:!!prop.expressionEnabled,expression_error:null};
        },
        add_effect:function(a) {
            args(a,['comp_id','layer_index','effect_name'],['parameters']);
            var c=item(a.comp_id,true);
            number(a.layer_index,'layer_index',1,c.numLayers,true);
            var l=c.layer(a.layer_index);
            if(l.locked) fail('Layer is locked');
            text(a.effect_name,'effect_name',255);
            var parade=l.property('ADBE Effect Parade');
            if(!parade) fail('Layer type does not support effects');
            if(typeof parade.canAddProperty==='function' && !parade.canAddProperty(a.effect_name)) fail('Effect cannot be added: ' + a.effect_name);
            var paramKeys=[], k;
            if(own(a,'parameters')) {
                if(!a.parameters || typeof a.parameters!=='object' || a.parameters instanceof Array) fail('parameters must be an object');
                for(k in a.parameters) if(own(a.parameters,k)) {
                    text(k,'parameter name',255);
                    validatePropertyValue(a.parameters[k],'parameter ' + k);
                    paramKeys.push(k);
                }
                if(paramKeys.length>64) fail('Too many parameters');
            }
            touch();
            var eff=parade.addProperty(a.effect_name);
            if(!eff) fail('Failed to add effect: ' + a.effect_name);
            var i, p;
            for(i=0;i<paramKeys.length;i++) {
                k=paramKeys[i];
                p=eff.property(k);
                if(!p) fail('Effect parameter not found: ' + k);
                p.setValue(a.parameters[k]);
            }
            return {comp_id:c.id,layer_index:l.index,effect_index:eff.propertyIndex||parade.numProperties,name:eff.name,match_name:eff.matchName||null,applied_parameters:paramKeys};
        },
        list_output_templates:function(a) {
            args(a,[],[]);
            var p=project(), q=p.renderQueue, omTemplates=[], rsTemplates=[], tempRq=null, i, firstComp=null;
            if(q.numItems>=1 && q.item(1).numOutputModules>=1) {
                omTemplates=copyStringArray(q.item(1).outputModule(1).templates);
                rsTemplates=copyStringArray(q.item(1).templates);
                return {output_module_templates:omTemplates,render_settings_templates:rsTemplates};
            }
            if(q.rendering) fail('Render queue is busy');
            for(i=1;i<=p.numItems;i++) { if(p.item(i) instanceof CompItem) { firstComp=p.item(i); break; } }
            if(!firstComp) return {output_module_templates:[],render_settings_templates:[],note:'Add a composition or render queue item to query AE templates'};
            try {
                tempRq=q.items.add(firstComp);
                omTemplates=copyStringArray(tempRq.outputModule(1).templates);
                rsTemplates=copyStringArray(tempRq.templates);
            } finally {
                if(tempRq) tempRq.remove();
            }
            return {output_module_templates:omTemplates,render_settings_templates:rsTemplates};
        },
        undo:function(a) {
            args(a,[],['action','steps']);
            var action=own(a,'action') ? a.action : 'undo';
            if(action!=='undo' && action!=='redo') fail('action must be undo or redo');
            var steps=own(a,'steps') ? number(a.steps,'steps',1,50,true) : 1;
            var p=project();
            if(p.renderQueue && p.renderQueue.rendering) fail('Cannot undo while render queue is rendering');
            if(typeof app.executeCommand!=='function') fail('app.executeCommand is unavailable on this AE version');
            var cmdId=0;
            if(typeof app.findMenuCommandId==='function') cmdId=app.findMenuCommandId(action==='redo'?'Redo':'Undo');
            if(!cmdId) cmdId=(action==='redo'?2035:16);
            touch();
            var i;
            for(i=0;i<steps;i++) app.executeCommand(cmdId);
            return {action:action,steps_executed:steps,command_id:cmdId};
        }
    };
    function dispatch(raw) {
        var op,undo=false,result; touched=false;
        try {
            var job=AEMCPJSON.parse(raw); op=job.operation;
            if(typeof op!=='string' || !own(operations,op)) fail('Operation is not allowed');
            if(typeof job.expires_at!=='number' || !isFinite(job.expires_at) || job.expires_at<=new Date().getTime()/1000) fail('Job has expired');
            if(op!=='session_info' && op!=='project_info' && op!=='get_comp_info' && op!=='list_output_templates' && op!=='export_frame' && op!=='render_comp' && op!=='undo') {
                app.beginUndoGroup('Adobe MCP: '+op);
                undo=true;
            }
            result={success:true,data:operations[op](job.args)};
            if(AEMCPJSON.stringify(result).length>150000) fail('Project response exceeds limit; reduce project size before inspecting');
        } catch(e) { result={success:false,error:{code:'ae_error',message:String(e && e.message?e.message:e).slice(0,1000)},outcome_unknown:touched}; }
        finally { if(undo) { try { app.endUndoGroup(); } catch(undoError) { result={success:false,error:{code:'undo_error',message:'Undo group cleanup failed; inspect After Effects'},outcome_unknown:touched}; } } }
        return AEMCPJSON.stringify(result);
    }
    return {dispatch:dispatch};
}());
