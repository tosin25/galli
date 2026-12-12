// Galley: draw an approved concept (items from copilot/svg2indd.py) as a native InDesign spread.
// Every shape is an editable polygon (bezier paths, fills, strokes, opacity) and every line of text a live text frame,
// at the same place, size and colour as in the concept.
// Arguments (app.scriptArgs): galley_items (JSON file), galley_out (.indd), galley_jpg (spread preview)
#target indesign
(function () {
  var SA = app.scriptArgs;
  function readJSON(f) { f.encoding = 'UTF-8'; f.open('r'); var s = f.read(); f.close(); return eval('(' + s + ')'); }
  var D = readJSON(File(SA.getValue('galley_items'))), IT = D.items, PW = D.page_w, PH = D.page_h;
  var OUTF = File(SA.getValue('galley_out')), JPG = File(SA.getValue('galley_jpg'));
  var report = {shapes: 0, texts: 0, failed: 0, fonts_missing: [], errors: []};

  var doc = app.documents.add(false); // built hidden (faster), shown at the end
  doc.viewPreferences.horizontalMeasurementUnits = MeasurementUnits.MILLIMETERS;
  doc.viewPreferences.verticalMeasurementUnits = MeasurementUnits.MILLIMETERS;
  doc.viewPreferences.rulerOrigin = RulerOrigin.SPREAD_ORIGIN;
  doc.zeroPoint = [0, 0];
  with (doc.documentPreferences) { pageWidth = PW; pageHeight = PH; facingPages = true; pagesPerDocument = 2;
    documentBleedTopOffset = 3; documentBleedUniformSize = true; }
  with (doc.marginPreferences) { top = 12; bottom = 12; left = 12; right = 12; }
  var sec = doc.sections[0]; sec.continueNumbering = false; sec.pageNumberStart = 2; // page 1 is a left page: one spread
  var spread = doc.spreads[0];
  var layer = doc.layers[0]; layer.name = 'Concept';
  var NONE = doc.swatches.itemByName('None');

  var colors = {};
  function color(hex) {
    if (!hex || hex == 'none') return NONE;
    if (colors[hex]) return colors[hex];
    var r = parseInt(hex.substr(1, 2), 16), g = parseInt(hex.substr(3, 2), 16), b = parseInt(hex.substr(5, 2), 16);
    var c = doc.colors.itemByName('G ' + hex);
    if (!c.isValid) c = doc.colors.add({name: 'G ' + hex, model: ColorModel.PROCESS, space: ColorSpace.RGB, colorValue: [r, g, b]});
    return (colors[hex] = c);
  }

  var GENERIC = {'sans-serif': 'Arial', 'serif': 'Georgia', 'cursive': 'Comic Sans MS', 'monospace': 'Courier New', 'system-ui': 'Segoe UI'};
  var STYLES = {900: ['Black', 'Heavy', 'ExtraBold', 'Bold', 'Regular'], 800: ['ExtraBold', 'Black', 'Heavy', 'Bold', 'Regular'],
                700: ['Bold', 'Semibold', 'SemiBold', 'Black', 'Regular'], 400: ['Regular', 'Roman', 'Book', 'Medium', 'Normal']};
  var fontCache = {};
  function font(list, w, italic) {
    var key = list.join('|') + w + italic;
    if (fontCache[key] !== undefined) return fontCache[key];
    var found = null, styles = STYLES[w] || STYLES[400];
    for (var i = 0; i < list.length && !found; i++) {
      var fam = GENERIC[list[i]] || list[i];
      for (var j = 0; j < styles.length && !found; j++) {
        var st = italic ? (styles[j] == 'Regular' ? 'Italic' : styles[j] + ' Italic') : styles[j];
        var f = app.fonts.itemByName(fam + '\t' + st);
        try { if (f.status == FontStatus.INSTALLED) found = f; } catch (e) {} // itemByName "finds" missing fonts too
      }
      if (!found && i == 0) report.fonts_missing.push(list[0]);
    }
    if (!found) { // the closest installed weight
      var fbs = w >= 800 ? ['Segoe UI\tBlack', 'Arial Black\tRegular', 'Arial\tBold'] : w >= 700 ? ['Segoe UI\tBold', 'Arial\tBold'] : ['Segoe UI\tRegular', 'Arial\tRegular'];
      for (var k = 0; k < fbs.length && !found; k++) { var g = app.fonts.itemByName(fbs[k]); try { if (g.status == FontStatus.INSTALLED) found = g; } catch (e) {} }
    }
    return (fontCache[key] = found);
  }

  function shape(it) {
    var p = spread.polygons.add(layer);
    p.paths[0].entirePath = it.paths[0];
    if (!it.closed[0]) p.paths[0].pathType = PathType.OPEN_PATH;
    for (var i = 1; i < it.paths.length; i++) {
      var q = p.paths.add(); q.entirePath = it.paths[i];
      if (!it.closed[i]) q.pathType = PathType.OPEN_PATH;
    }
    // the concept's crop (clip-path), then the page edge: nothing hangs onto the pasteboard (bleed 3 mm kept)
    if (it.clip) { try { var c = spread.polygons.add(layer); c.paths[0].entirePath = it.clip[0]; p = p.intersectPath(c); } catch (e) {} }
    var gb = p.geometricBounds;
    if (gb[0] < -3 || gb[1] < -3 || gb[2] > PH + 3 || gb[3] > 2 * PW + 3) {
      try { var pg = spread.rectangles.add(layer, {geometricBounds: [-3, -3, PH + 3, 2 * PW + 3]}); p = p.intersectPath(pg); } catch (e) {}
    }
    p.fillColor = color(it.fill);
    p.strokeColor = color(it.stroke);
    if (it.stroke != 'none') {
      p.strokeWeight = Math.max(0.1, it.sw); p.strokeAlignment = StrokeAlignment.CENTER_ALIGNMENT;
      if (it.cap == 'round') { p.endCap = EndCap.ROUND_END_CAP; p.endJoin = EndJoin.ROUND_END_JOIN; }
      if (it.dash) { var ds = doc.strokeStyles.itemByName('Dashed'); if (ds.isValid) p.strokeType = ds; }
    } else p.strokeWeight = 0;
    if (it.op < 100) p.transparencySettings.blendingSettings.opacity = it.op;
    if (it.fop < 1 && it.fill != 'none') p.fillTransparencySettings.blendingSettings.opacity = Math.round(it.fop * 100);
    report.shapes++;
  }

  function text(it) {
    var maxSize = 0, len = 0, i;
    for (i = 0; i < it.runs.length; i++) { maxSize = Math.max(maxSize, it.runs[i].size); len += it.runs[i].t.length; }
    var mm = maxSize / 2.8346, asc = mm * 0.8, w = Math.max(5, len * mm * 0.62 + 2), x0 = it.x;
    if (it.anchor == 'middle') x0 = it.x - w / 2; else if (it.anchor == 'end') x0 = it.x - w;
    var tf = spread.textFrames.add(layer, {geometricBounds: [it.y - asc, x0, it.y - asc + mm * 1.4, x0 + w]});
    with (tf.textFramePreferences) { insetSpacing = [0, 0, 0, 0]; firstBaselineOffset = FirstBaseline.FIXED_HEIGHT;
      minimumFirstBaselineOffset = asc; verticalJustification = VerticalJustification.TOP_ALIGN; }
    var story = tf.parentStory, at = 0;
    for (i = 0; i < it.runs.length; i++) {
      var r = it.runs[i];
      story.insertionPoints[-1].contents = r.t;
      var rng = story.characters.itemByRange(at, at + r.t.length - 1); at += r.t.length;
      var f = font(r.fonts, r.w, r.italic);
      try { if (f) rng.appliedFont = f; } catch (e) {}
      rng.pointSize = r.size; rng.leading = r.size * 1.2; rng.fillColor = color(r.fill);
      if (it.ls) rng.tracking = it.ls;
      rng.hyphenation = false;
    }
    var para = story.paragraphs[0];
    para.justification = it.anchor == 'middle' ? Justification.CENTER_ALIGN : it.anchor == 'end' ? Justification.RIGHT_ALIGN : Justification.LEFT_ALIGN;
    // the frame hugs its line: no wrapping, it grows from the anchor side like the concept's text
    try {
      tf.textFramePreferences.autoSizingReferencePoint = it.anchor == 'middle' ? AutoSizingReferenceEnum.TOP_CENTER_POINT :
        it.anchor == 'end' ? AutoSizingReferenceEnum.TOP_RIGHT_POINT : AutoSizingReferenceEnum.TOP_LEFT_POINT;
      tf.textFramePreferences.useNoLineBreaksForAutoSizing = true;
      tf.textFramePreferences.autoSizingType = AutoSizingTypeEnum.WIDTH_ONLY;
    } catch (e) {}
    if (it.op < 100) tf.transparencySettings.blendingSettings.opacity = it.op;
    if (it.rot) { try { tf.rotationAngle = it.rot; } catch (e) {} }
    report.texts++;
  }

  for (var i = 0; i < IT.length; i++) {
    try { if (IT[i].k == 'path') shape(IT[i]); else text(IT[i]); }
    catch (e) { report.failed++; if (report.errors.length < 8) report.errors.push(IT[i].k + ' ' + i + ': ' + e.message); }
  }
  doc.save(OUTF);
  try {
    app.jpegExportPreferences.jpegExportRange = ExportRangeOrAllPages.EXPORT_ALL;
    app.jpegExportPreferences.exportingSpread = true;
    app.jpegExportPreferences.exportResolution = 96;
    app.jpegExportPreferences.jpegQuality = JPEGOptionsQuality.HIGH;
    doc.exportFile(ExportFormat.JPG, JPG);
  } catch (e) { report.errors.push('preview: ' + e.message); }
  doc.close(SaveOptions.NO);
  app.open(OUTF); // shown in a window, on the spread
  var rf = File(OUTF.fsName.replace(/\.indd$/i, '_report.json')); rf.encoding = 'UTF-8'; rf.open('w');
  rf.write('{"shapes":' + report.shapes + ',"texts":' + report.texts + ',"failed":' + report.failed +
           ',"fonts_missing":["' + report.fonts_missing.join('","').replace(/\\/g, '') + '"],"errors":["' +
           report.errors.join('","').replace(/"/g, "'").replace(/\\/g, '/') + '"]}');
  rf.close();
})();
