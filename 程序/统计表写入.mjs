import fs from 'node:fs/promises';
import path from 'node:path';
import {createRequire} from 'node:module';
import {pathToFileURL} from 'node:url';

const [planPath, resultPath] = process.argv.slice(2);
let stage = 'read_plan';
const textValue = value => value.startsWith('=') ? `'${value}` : value;
const countFields = ['total', 'used', 'submitted', 'success', 'failed', 'pending', 'unused'];

try {
  const plan = JSON.parse((await fs.readFile(planPath, 'utf8')).replace(/^\uFEFF/, ''));
  if (!plan || !path.isAbsolute(plan.output || '') || !Array.isArray(plan.batches)) throw new Error();
  for (const property of ['preview', 'inspect']) {
    if (plan[property] !== undefined && !path.isAbsolute(plan[property])) throw new Error();
  }
  const rows = plan.batches.map(batch => {
    if (!batch || typeof batch.batch_id !== 'string' || typeof batch.source !== 'string'
        || typeof batch.complete !== 'boolean'
        || !/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(batch.updated_beijing || '')
        || countFields.some(field => !Number.isSafeInteger(batch[field]) || batch[field] < 0)) throw new Error();
    // Store Beijing wall-clock components as an Excel date, without a local-zone conversion.
    const dateText = batch.updated_beijing.replace(' ', 'T') + 'Z';
    const updated = new Date(dateText);
    if (!Number.isFinite(updated.valueOf()) || updated.toISOString().slice(0, 19) !== dateText.slice(0, 19)) throw new Error();
    // A sub-millisecond guard avoids a binary serial rounding into the previous second.
    const excelDate = updated.valueOf() / 86400000 + 25569 + 1e-9;
    return [textValue(batch.batch_id), batch.total, batch.used, batch.submitted,
            batch.success, batch.failed, batch.pending, batch.unused, null,
            batch.complete ? '全部处理完' : batch.unused === 0 ? '已使用完，待确认' : '未全部处理完',
            excelDate, textValue(batch.source)];
  });

  stage = 'load_engine';
  const require = createRequire(import.meta.url);
  const bases = [path.resolve(path.dirname(process.execPath), '..'),
    path.join(process.env.USERPROFILE || '', '.cache', 'codex-runtimes', 'codex-primary-runtime', 'dependencies', 'node')];
  const entry = require.resolve('@oai/artifact-tool', {paths: bases});
  const {Workbook, SpreadsheetFile} = await import(pathToFileURL(entry).href);

  stage = 'build_workbook';
  const book = Workbook.create();
  const sheet = book.worksheets.add('批次统计');
  sheet.showGridLines = false;
  sheet.tabColor = '#24476B';
  const lastRow = Math.max(6, rows.length + 5);
  const area = sheet.getRange(`A1:L${lastRow}`);
  area.format.font = {name: 'Arial', size: 11, color: '#202B36'};
  area.format.verticalAlignment = 'center';
  area.format.rowHeight = 26;
  sheet.getRange('A1:L1').format.rowHeight = 11;
  sheet.getRange('A2').values = [['整批邮箱任务统计']];
  sheet.getRange('A2').format.font = {name: 'Arial', size: 15, bold: true, color: '#24476B'};
  sheet.getRange('A2:L2').format.rowHeight = 32;
  sheet.getRange('A2:L2').format.borders = {bottom: {style: 'thin', color: '#C8D4DF'}};
  sheet.getRange('A3').values = [['每份完整邮箱清单为一批，重试不重复计数。成功率＝确认成功数÷总邮箱数。']];
  sheet.getRange('A3').format.font = {name: 'Arial', size: 10, color: '#657384'};
  sheet.getRange('A4:L4').format.rowHeight = 10;
  sheet.getRange('A5:L5').values = [[
    '批次编号', '总邮箱数', '已使用邮箱', '已提交注册', '确认成功', '失败/未验证',
    '待确认/待重试', '未使用', '成功率', '状态', '统计时间(北京时间)', '来源文件',
  ]];
  sheet.getRange('A5:L5').format = {
    fill: '#24476B',
    font: {name: 'Arial', size: 11, bold: true, color: '#FFFFFF'},
    horizontalAlignment: 'center', verticalAlignment: 'center', rowHeight: 32,
    borders: {insideVertical: {style: 'thin', color: '#FFFFFF'}},
  };
  const widths = [29, 11, 13, 13, 12, 15, 18, 11, 12, 20, 28, 27];
  for (let column = 0; column < widths.length; column++) {
    const letter = String.fromCharCode(65 + column);
    sheet.getRange(`${letter}1:${letter}${lastRow}`).format.columnWidth = widths[column];
  }
  if (rows.length) {
    sheet.getRange(`A6:L${lastRow}`).values = rows;
    sheet.getRange(`B6:I${lastRow}`).format.horizontalAlignment = 'right';
    sheet.getRange(`B6:H${lastRow}`).setNumberFormat('#,##0');
    sheet.getRange(`I6:I${lastRow}`).setNumberFormat('0.0%');
    sheet.getRange(`K6:K${lastRow}`).setNumberFormat('yyyy-mm-dd hh:mm:ss');
    sheet.getRange(`K6:K${lastRow}`).format.horizontalAlignment = 'center';
    for (let index = 0; index < rows.length; index++) {
      const row = index + 6;
      sheet.getRange(`I${row}`).formulas = [[`=IF(B${row}=0,0,E${row}/B${row})`]];
      if (index % 2 === 0) sheet.getRange(`A${row}:L${row}`).format.fill = '#EFF4F8';
    }
    sheet.getRange(`J6:J${lastRow}`).conditionalFormats.add('containsText', {
      text: '未全部处理完', format: {fill: '#FFF1CE', font: {color: '#775215'}},
    });
    sheet.getRange(`J6:J${lastRow}`).conditionalFormats.add('containsText', {
      text: '待确认', format: {fill: '#FFF1CE', font: {color: '#775215'}},
    });
    if (rows.length > 12) sheet.freezePanes.freezeRows(5);
  }
  book.recalculate();

  if (plan.inspect) {
    stage = 'inspect_workbook';
    const check = await book.inspect({kind: 'table', range: `批次统计!A5:L${Math.min(lastRow, 12)}`,
      include: 'values,formulas', tableMaxRows: 8, tableMaxCols: 12, maxChars: 6000});
    const errors = await book.inspect({kind: 'match',
      searchTerm: '#REF!|#DIV/0!|#VALUE!|#NAME\\?|#N/A|#NUM!|#NULL!|#SPILL!|#CALC!',
      options: {useRegex: true, maxResults: 25}, summary: 'formula error scan', maxChars: 1500});
    await fs.writeFile(plan.inspect, `${check.ndjson}\n${errors.ndjson}\n`, 'utf8');
  }
  if (plan.preview) {
    stage = 'render_workbook';
    const preview = await book.render({sheetName: '批次统计', range: `A1:L${Math.min(lastRow + 1, 12)}`,
      scale: 1.3, format: 'png'});
    await fs.writeFile(plan.preview, new Uint8Array(await preview.arrayBuffer()));
  }
  stage = 'export_workbook';
  await fs.mkdir(path.dirname(plan.output), {recursive: true});
  await (await SpreadsheetFile.exportXlsx(book)).save(plan.output);
  await fs.writeFile(resultPath, JSON.stringify({ok: true, rows: rows.length}), 'utf8');
} catch {
  // Report a finite stage name, never raw engine exceptions or source values.
  if (resultPath) {
    await fs.writeFile(resultPath, JSON.stringify({ok: false, stage}), 'utf8').catch(() => {});
  }
  process.exitCode = 1;
}
