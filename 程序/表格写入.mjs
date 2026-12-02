import fs from 'node:fs/promises';
import path from 'node:path';
import {createRequire} from 'node:module';
import {pathToFileURL} from 'node:url';

const [payloadPath,resultPath]=process.argv.slice(2);
let stage='read_plan';
try {
  const plan=JSON.parse(await fs.readFile(payloadPath,'utf8'));
  stage='load_engine';
  const require=createRequire(import.meta.url);
  const bases=[path.resolve(path.dirname(process.execPath),'..'),
    path.join(process.env.USERPROFILE||'', '.cache','codex-runtimes','codex-primary-runtime','dependencies','node')];
  const entry=require.resolve('@oai/artifact-tool',{paths:bases});
  const {FileBlob,SpreadsheetFile}=await import(pathToFileURL(entry).href);
  stage='import_workbook';
  const book=await SpreadsheetFile.importXlsx(await FileBlob.load(plan.input));
  const sheet=book.worksheets.getItem('账号资料');
  sheet.freezePanes.unfreeze();
  if(plan.freezeRows) sheet.freezePanes.freezeRows(plan.freezeRows);
  if(plan.freezeColumns) sheet.freezePanes.freezeColumns(plan.freezeColumns);
  stage='write_cells';
  for (const row of plan.extendedRows) {
    sheet.getRange(`A${row}:I${row}`).copyFrom(sheet.getRange(`A${plan.styleRow}:I${plan.styleRow}`),'all');
    sheet.getRange(`A${row}:I${row}`).clear({applyTo:'contents'});
  }
  for (const change of plan.changes) {
    const cell=sheet.getRange(change.address);
    if (change.kind==='date') {
      cell.values=[[new Date(change.value+'T00:00:00.000Z')]];
      cell.setNumberFormat('yyyy-mm-dd');
    } else {
      const value=change.value.startsWith('=')?"'"+change.value:change.value;
      cell.values=[[value]];
      cell.setNumberFormat('@');
    }
  }
  book.recalculate();
  stage='export_workbook';
  await (await SpreadsheetFile.exportXlsx(book)).save(plan.output);
  await fs.writeFile(resultPath,JSON.stringify({ok:true,cells:plan.changes.length}),'utf8');
} catch {
  // Never expose workbook values, tokens, or raw engine exception messages.
  if(resultPath) await fs.writeFile(resultPath,JSON.stringify({ok:false,stage}),'utf8');
  process.exitCode=1;
}
