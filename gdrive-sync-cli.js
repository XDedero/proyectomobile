/**
 * ============================================================================
 * PUENTE CLI NODE.JS PARA SUBIDA Y SINCRONIZACIÓN AUTOMÁTICA EN GOOGLE DRIVE
 * ============================================================================
 * Usa exclusivamente google-drive.js (100% JavaScript, sin librerías Python).
 * Sube/actualiza automáticamente archivos .pdf a la carpeta "pdf" y archivos
 * .xlsx / .csv a la carpeta "excel(xlsx-csv)", devolviendo el Drive File ID real.
 */

const fs = require('fs');
const path = require('path');
const { Readable, Transform } = require('stream');
const { pipeline } = require('stream/promises');
const { GOOGLE_DRIVE_CONFIG, GoogleDriveAuth, GoogleDriveService } = require('./google-drive.js');
const { attachMetadata, readMetadata } = require('./scripts/cloud-workbook.js');

async function cloudProjects() {
    const [pdfs, books] = await Promise.all([
        GoogleDriveService.listFilesInFolder(GOOGLE_DRIVE_CONFIG.FOLDERS.PDF),
        GoogleDriveService.listFilesInFolder(GOOGLE_DRIVE_CONFIG.FOLDERS.EXCEL_CSV),
    ]);
    const pdfCounts = new Map();
    for (const file of pdfs) {
        const key = file.appProperties?.associationKey;
        if (key) pdfCounts.set(key, (pdfCounts.get(key) || 0) + 1);
    }
    const booksByKey = new Map();
    for (const file of books) {
        const key = file.appProperties?.associationKey;
        if (!key) continue;
        const list = booksByKey.get(key);
        if (list) list.push(file);
        else booksByKey.set(key, [file]);
    }
    const projects = [];
    for (const pdf of pdfs) {
        const key = pdf.appProperties?.associationKey;
        if (!key || !/\.pdf$/i.test(pdf.name) || pdfCounts.get(key) !== 1) continue;
        const matching = booksByKey.get(key);
        if (!matching || matching.length !== 1 || !/\.xlsx$/i.test(matching[0].name)) continue;
        const excel = matching[0];
        projects.push({
            id: pdf.id,
            name: pdf.name,
            date: excel.modifiedTime || pdf.modifiedTime,
            projectKey: key,
            pdfVersion: pdf.modifiedTime,
            excelId: excel.id,
            excelName: excel.name,
        });
    }
    return projects;
}

async function cloudPublishTarget(pdfId, knownExcelId = '') {
    if (typeof pdfId !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(pdfId)) throw new Error('Identificador de PDF no válido.');
    const hasKnownExcel = typeof knownExcelId === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(knownExcelId);
    const [file, knownExcel] = await Promise.all([
        GoogleDriveService.fileMetadata(pdfId),
        hasKnownExcel ? GoogleDriveService.fileMetadata(knownExcelId).catch(() => null) : Promise.resolve(null),
    ]);
    if (!file || file.trashed || !file.parents?.includes(GOOGLE_DRIVE_CONFIG.FOLDERS.PDF) || !/\.pdf$/i.test(file.name)) return null;
    const key = file.appProperties?.associationKey;
    if (!key) throw new Error('El PDF no tiene una asociación válida en Drive.');
    if (knownExcel && !knownExcel.trashed
            && knownExcel.parents?.includes(GOOGLE_DRIVE_CONFIG.FOLDERS.EXCEL_CSV)
            && /\.xlsx$/i.test(knownExcel.name)
            && knownExcel.appProperties?.associationKey === key) {
        const targetObj = {
            id: file.id, name: file.name, projectKey: key, pdfVersion: file.modifiedTime,
            excelId: knownExcel.id, excelName: knownExcel.name, date: knownExcel.modifiedTime || file.modifiedTime,
            pdfRevision: file.version, excelRevision: knownExcel.version,
            pdfChecksum: file.sha256Checksum, excelChecksum: knownExcel.sha256Checksum,
            pdfMd5: file.md5Checksum, excelMd5: knownExcel.md5Checksum,
            pdfSize: file.size, excelSize: knownExcel.size,
        };
        Object.defineProperty(targetObj, '_knownPdfFile', { value: file, enumerable: false });
        Object.defineProperty(targetObj, '_knownExcelFile', { value: knownExcel, enumerable: false });
        return targetObj;
    }
    const [pdfs, books] = await Promise.all([
        GoogleDriveService.listFilesInFolder(GOOGLE_DRIVE_CONFIG.FOLDERS.PDF, key),
        GoogleDriveService.listFilesInFolder(GOOGLE_DRIVE_CONFIG.FOLDERS.EXCEL_CSV, key),
    ]);
    const pdf = pdfs.find(file => file.id === pdfId && /\.pdf$/i.test(file.name));
    if (!pdf) return null;
    if (pdfs.filter(file => file.appProperties?.associationKey === key).length !== 1) throw new Error('La asociación del PDF en Drive no es única.');
    const matching = books.filter(file => file.appProperties?.associationKey === key);
    if (matching.length > 1 || (matching.length && !/\.xlsx$/i.test(matching[0].name))) throw new Error('La asociación del Excel en Drive no es única o no es válida.');
    const excel = matching[0];
    const project = { id: pdf.id, name: pdf.name, projectKey: key, pdfVersion: pdf.modifiedTime,
        excelId: excel?.id || null, excelName: excel?.name || '', date: excel?.modifiedTime || pdf.modifiedTime,
        pdfRevision: pdf.version, excelRevision: excel?.version,
        pdfChecksum: pdf.sha256Checksum, excelChecksum: excel?.sha256Checksum,
        pdfMd5: pdf.md5Checksum, excelMd5: excel?.md5Checksum,
        pdfSize: pdf.size, excelSize: excel?.size };
    Object.defineProperty(project, '_knownPdfFile', { value: pdf, enumerable: false });
    if (excel) Object.defineProperty(project, '_knownExcelFile', { value: excel, enumerable: false });
    return project;
}

async function downloadProjectFile(id, destination, limit) {
    const response = await GoogleDriveService._fetchWithAuth(
        `${GoogleDriveService.BASE_URL}/files/${encodeURIComponent(id)}?alt=media`,
    );
    if (!response.ok || !response.body) throw new Error('No se pudo descargar un archivo del proyecto.');
    let size = 0;
    const enforceLimit = new Transform({
        transform(chunk, encoding, done) {
            size += chunk.length;
            if (size > limit) done(new Error('El archivo de Drive supera el tamaño permitido.'));
            else done(null, chunk);
        },
    });
    await pipeline(Readable.fromWeb(response.body), enforceLimit, fs.createWriteStream(destination, { flags: 'wx' }));
}

async function deleteProjectFiles(ids) {
    if (ids.some(id => typeof id !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(id))) throw new Error('Identificador de Drive no válido.');
    for (const id of ids) {
        const response = await GoogleDriveService._fetchWithAuth(`${GoogleDriveService.BASE_URL}/files/${id}`, {
            method: 'DELETE',
        });
        if (!response.ok && response.status !== 404) {
            throw new Error('No se pudo eliminar permanentemente un archivo de Drive.');
        }
    }
}

const AUTH_WRITE_URL =
    'https://accounts.google.com/o/oauth2/v2/auth?' +
    new URLSearchParams({
        redirect_uri: 'https://developers.google.com/oauthplayground',
        prompt: 'consent',
        response_type: 'code',
        client_id: GOOGLE_DRIVE_CONFIG.CLIENT_ID,
        scope: 'https://www.googleapis.com/auth/drive',
        access_type: 'offline'
    }).toString();

function parseArgs(argv) {
    const args = {};
    for (let i = 2; i < argv.length; i++) {
        const arg = argv[i];
        if (arg.startsWith('--')) {
            const key = arg.slice(2);
            const next = argv[i + 1];
            if (next && !next.startsWith('--')) {
                args[key] = next;
                i++;
            } else {
                args[key] = true;
            }
        }
    }
    return args;
}

async function exchangeAuthCode(rawInput) {
    let code = String(rawInput || '').trim();
    if (code.includes('code=')) {
        const match = code.match(/[?&]code=([^&\s]+)/);
        if (match) code = decodeURIComponent(match[1]);
    }
    if (!code) {
        throw new Error('No se encontró un código de autorización válido.');
    }

    const res = await fetch('https://oauth2.googleapis.com/token', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({
            code: code,
            client_id: GOOGLE_DRIVE_CONFIG.CLIENT_ID,
            client_secret: GOOGLE_DRIVE_CONFIG.CLIENT_SECRET,
            redirect_uri: 'https://developers.google.com/oauthplayground',
            grant_type: 'authorization_code'
        })
    });

    const data = await res.json();
    if (!res.ok || !data.access_token) {
        throw new Error(data.error_description || data.error || 'Error al canjear el código OAuth.');
    }

    // Guardar en gdrive-token.json
    const tokenPath = path.join(__dirname, 'gdrive-token.json');
    let existing = {};
    if (fs.existsSync(tokenPath)) {
        try { existing = JSON.parse(fs.readFileSync(tokenPath, 'utf8')); } catch (_) {}
    }
    const merged = Object.assign({}, existing, data);
    fs.writeFileSync(tokenPath, JSON.stringify(merged, null, 2), 'utf8');

    // Actualizar google-drive.js
    const jsFiles = [
        path.join(__dirname, 'google-drive.js'),
    ];
    for (const file of jsFiles) {
        if (fs.existsSync(file)) {
            let content = fs.readFileSync(file, 'utf8');
            content = content.replace(/ACCESS_TOKEN:\s*'[^']*'/, `ACCESS_TOKEN: '${merged.access_token}'`);
            if (merged.refresh_token) {
                content = content.replace(/REFRESH_TOKEN:\s*'[^']*'/, `REFRESH_TOKEN: '${merged.refresh_token}'`);
            }
            fs.writeFileSync(file, content, 'utf8');
        }
    }

    // Actualizar credenciales_google_drive.txt
    const credPath = path.join(__dirname, 'credenciales_google_drive.txt');
    if (fs.existsSync(credPath)) {
        let txt = fs.readFileSync(credPath, 'utf8');
        txt = txt.replace(/Alcances\/Scopes\s*:.*$/m, `Alcances/Scopes : ${merged.scope || 'https://www.googleapis.com/auth/drive'}`);
        txt = txt.replace(/Access Token \(Actual\):\r?\n[^\r\n]+/, `Access Token (Actual):\n${merged.access_token}`);
        if (merged.refresh_token) {
            txt = txt.replace(/Refresh Token \(Permanente[^\r\n]*\):\r?\n[^\r\n]+/, `Refresh Token (Permanente - usado para renovar automáticamente el Access Token):\n${merged.refresh_token}`);
        }
        fs.writeFileSync(credPath, txt, 'utf8');
    }

    return merged;
}

async function main() {
    const args = parseArgs(process.argv);

    if (args['print-auth-url']) {
        console.log(JSON.stringify({ ok: true, authUrl: AUTH_WRITE_URL }));
        return;
    }

    if (args['exchange-code']) {
        try {
            const tokenData = await exchangeAuthCode(args['exchange-code']);
            console.log(JSON.stringify({
                ok: true,
                scope: tokenData.scope,
                canWrite: String(tokenData.scope || '').includes('drive') && !String(tokenData.scope || '').endsWith('readonly')
            }));
        } catch (err) {
            console.log(JSON.stringify({ ok: false, error: err.message }));
            process.exit(1);
        }
        return;
    }

    const isFastAuthCommand = Boolean(
        args['list-projects'] || args['publish-target'] || args['read-project']
        || args['read-workbook'] || args['read-pieces'] || args['publish-project'] || args.upload
    );
    let tokenInfo;
    if ((process.env.PLANOS_COMPANY_DRIVE || args['fast-auth'] || isFastAuthCommand) && !args['check-token']) {
        try {
            await GoogleDriveAuth.getValidToken();
            tokenInfo = { valid: true, canWrite: true };
        } catch (err) {
            tokenInfo = { valid: false, error: err.message };
        }
    } else {
        tokenInfo = await GoogleDriveAuth.validateToken();
    }
    if (!tokenInfo.valid) {
        console.log(JSON.stringify({
            ok: false,
            error: `Token de Google Drive inválido: ${tokenInfo.error}`,
            authUrl: AUTH_WRITE_URL
        }));
        process.exit(1);
    }

    if (args['publish-target']) {
        console.log(JSON.stringify({ ok: true, project: await cloudPublishTarget(args['drive-id'], args['excel-id'] || '') }));
        return;
    }

    if (args['read-pieces']) {
        const {findLibrary, readPieceIndex} = require('./scripts/piece-library.js');
        const library = await findLibrary(GoogleDriveService);
        let pieces = [];
        if (library) {
            const destination = path.join(args.output, 'pieces.xlsx');
            await downloadProjectFile(library.id, destination, 100*1024*1024);
            pieces = await readPieceIndex(fs.readFileSync(destination));
        }
        console.log(JSON.stringify({ok:true, library, pieces})); return;
    }

    if (args['list-projects']) {
        console.log(JSON.stringify({ ok: true, projects: await cloudProjects() }));
        return;
    }

    if (args['read-workbook']) {
        const project = await cloudPublishTarget(args['drive-id'], args['excel-id'] || '');
        if (!project?.excelId) throw new Error('El Excel del proyecto ya no está disponible.');
        await downloadProjectFile(project.excelId, path.join(args.output, 'project.xlsx'), 100 * 1024 * 1024);
        console.log(JSON.stringify({ ok: true, project }));
        return;
    }

    if (args['read-project']) {
        const project = await cloudPublishTarget(args['drive-id']);
        if (!project?.excelId) throw new Error('El par PDF y Excel ya no está disponible.');
        // Settle both transfers before the caller can remove the temporary directory.
        const results = await Promise.allSettled([
            downloadProjectFile(project.id, path.join(args.output, 'plan.pdf'), 20 * 1024 * 1024),
            downloadProjectFile(project.excelId, path.join(args.output, 'project.xlsx'), 100 * 1024 * 1024),
        ]);
        const failed = results.find(result => result.status === 'rejected');
        if (failed) throw failed.reason;
        const manifest = await readMetadata(fs.readFileSync(path.join(args.output, 'project.xlsx')),
            fs.readFileSync(path.join(args.output, 'plan.pdf')), project.projectKey);
        console.log(JSON.stringify({ ok: true, project, manifest }));
        return;
    }

    if (!tokenInfo.canWrite) {
        console.log(JSON.stringify({
            ok: false,
            readonlyScope: true,
            currentScope: tokenInfo.scope,
            error: `El token actual de Google Drive tiene alcance de SOLO LECTURA (${tokenInfo.scope}). Para subir archivos .pdf y .xlsx/.csv a tus carpetas se requiere el permiso 'https://www.googleapis.com/auth/drive'.`,
            authUrl: AUTH_WRITE_URL
        }));
        process.exit(2);
    }

    if (args['write-pieces']) {
        const {findLibrary, attachPieceIndex, writeLibrary} = require('./scripts/piece-library.js');
        const existing = await findLibrary(GoogleDriveService);
        if ((existing?.id || '') !== (args['drive-id'] || '') || (existing?.modifiedTime || '') !== (args['modified-time'] || '')) throw new Error('El catálogo cambió; se volverá a combinar antes de guardar.');
        const content = await attachPieceIndex(fs.readFileSync(args.file), JSON.parse(fs.readFileSync(args.index,'utf8')));
        const library = await writeLibrary(GoogleDriveService, existing, content);
        console.log(JSON.stringify({ok:true,library})); return;
    }
    if (args['publish-project']) {
        const spec = JSON.parse(fs.readFileSync(args.spec, 'utf8'));
        if (spec.workbookFile) spec.workbookBytes = fs.readFileSync(spec.workbookFile);
        if (spec.pdfFile) spec.pdfBytes = fs.readFileSync(spec.pdfFile);
        if (spec.manifestFile) spec.manifestData = JSON.parse(fs.readFileSync(spec.manifestFile, 'utf8'));
        const result = await publishProjectBatch(spec);
        console.log(JSON.stringify({ ok: true, ...result }));
        return;
    }

    if (args.upload) {
        const filePath = args.file;
        const fileName = args.name || path.basename(filePath);
        const associationKey = args.key || GoogleDriveService.generateAssociationKey(fileName);
        const localRecordKey = args['local-key'] || '';

        if (!filePath || !fs.existsSync(filePath)) {
            console.log(JSON.stringify({ ok: false, error: `Archivo local no encontrado: ${filePath}` }));
            process.exit(1);
        }

        let content = fs.readFileSync(filePath);
        if (args.manifest) {
            const pdfAuth = args['pdf-sha256'] || fs.readFileSync(args['project-source'] || args['pdf-source']);
            content = await attachMetadata(content, JSON.parse(fs.readFileSync(args.manifest, 'utf8')),
                pdfAuth, associationKey);
        }
        const record = await GoogleDriveService.upsertFileToProjectFolder({
            fileName,
            content,
            associationKey,
            localRecordKey,
            companyId: 1,
            driveTarget: args['create-only'] ? { missing: true, force: Boolean(args['force-replace']) }
                : args['drive-id'] ? { id: args['drive-id'], modifiedTime: args['modified-time'], force: Boolean(args['force-replace']) } : undefined,
        });

        console.log(JSON.stringify({ ok: true, record }));
        return;
    }

    if (args['delete-project']) {
        const project = (await cloudProjects()).find(item => item.id === args['drive-id']);
        if (!project || project.excelId !== args['excel-id']
                || (args['project-key'] && project.projectKey !== args['project-key'])) {
            throw new Error('El proyecto cambió o ya no está en Drive.');
        }
        await deleteProjectFiles([project.id, project.excelId]);
        console.log(JSON.stringify({ ok: true }));
        return;
    }
    if (args['restore-project']) {
        throw new Error('Los planos eliminados se borran permanentemente y no pueden restaurarse desde la papelera.');
    }

    if (args.delete) {
        const folderType = args.folder === 'excel' ? GOOGLE_DRIVE_CONFIG.FOLDERS.EXCEL_CSV : GOOGLE_DRIVE_CONFIG.FOLDERS.PDF;
        const result = await GoogleDriveService.deleteFileFromFolder({
            folderId: folderType,
            driveFileId: args['drive-id'] || '',
            localRecordKey: args['local-key'] || '',
            projectKey: args['project-key'] || '',
            fileName: args.name || ''
        });
        console.log(JSON.stringify({ ok: true, result }));
        return;
    }

    console.log(JSON.stringify({ ok: false, error: 'Acción no especificada (--upload, --delete, --exchange-code, --print-auth-url).' }));
    process.exit(1);
}

async function publishProjectBatch(spec, deps = {}) {
    const drive = deps.driveService || GoogleDriveService;
    const attach = deps.attachMetadata || attachMetadata;
    const targetResolver = deps.resolveTarget || cloudPublishTarget;
    let remote = spec.remote || null;
    if (spec.shared && !remote) {
        remote = await targetResolver(spec.pdfId, spec.expectedExcelId || '');
        if (!remote) throw new Error('El PDF original ya no está disponible en la nube.');
    }
    const associationKey = remote?.projectKey || spec.associationKey;
    const localPdfSha = String(spec.pdfSha256 || '').toLowerCase();
    const stripPdfTitle = (name) => String(name || '')
        .replace(/(?: - \d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})?\.pdf$/i, '')
        .trim()
        .toLowerCase();

    let pdfAction = 'upload';
    if (spec.shared && remote) {
        const remotePdfSha = String(remote.pdfChecksum || '').toLowerCase();
        if (remotePdfSha && localPdfSha && remotePdfSha === localPdfSha
                && stripPdfTitle(remote.name) === stripPdfTitle(spec.pdfName)) {
            pdfAction = 'skip';
        }
    }

    if (pdfAction !== 'skip' && !spec.pdfBytes && !spec.pdfFile) {
        const err = new Error('FALLBACK_PDF_UPLOAD_REQUIRED');
        err.fallbackPdfRequired = true;
        throw err;
    }

    const pdfTask = (pdfAction === 'skip' && remote)
        ? Promise.resolve({
            drive_file_id: remote.id,
            name: remote.name,
            modified_time: remote.pdfVersion,
            drive_version: remote.pdfRevision,
            sha256_checksum: remote.pdfChecksum,
            md5_checksum: remote.pdfMd5,
            size_bytes: remote.pdfSize ? Number(remote.pdfSize) : undefined,
            action: 'reused',
        })
        : (async () => {
            const pdfContent = spec.pdfBytes ? Buffer.from(spec.pdfBytes) : fs.readFileSync(spec.pdfFile);
            return drive.upsertFileToProjectFolder({
                fileName: spec.pdfName,
                content: pdfContent,
                associationKey,
                localRecordKey: spec.pdfLocalKey || associationKey,
                companyId: 1,
                driveTarget: remote ? {
                    id: remote.id,
                    modifiedTime: remote.pdfVersion,
                    force: Boolean(spec.forceReplace),
                    knownFile: remote._knownPdfFile || undefined,
                } : undefined,
            });
        })();

    const workbookTask = (async () => {
        let wbContent = spec.workbookBytes ? Buffer.from(spec.workbookBytes) : fs.readFileSync(spec.workbookFile);
        if (spec.manifestData || spec.manifestFile) {
            const manifestObj = spec.manifestData || JSON.parse(fs.readFileSync(spec.manifestFile, 'utf8'));
            const pdfAuth = localPdfSha || (spec.pdfBytes ? Buffer.from(spec.pdfBytes) : fs.readFileSync(spec.pdfFile));
            wbContent = await attach(wbContent, manifestObj, pdfAuth, associationKey);
        }
        const excelTarget = spec.shared && remote
            ? (remote.excelId
                ? {
                    id: remote.excelId,
                    modifiedTime: remote.date,
                    force: Boolean(spec.forceReplace),
                    knownFile: remote._knownExcelFile || undefined,
                }
                : { missing: true, force: Boolean(spec.forceReplace) })
            : undefined;
        return drive.upsertFileToProjectFolder({
            fileName: spec.workbookName,
            content: wbContent,
            associationKey,
            localRecordKey: spec.workbookLocalKey || `${associationKey}_xlsx`,
            companyId: 1,
            driveTarget: excelTarget,
        });
    })();

    const [pdfRec, workbookRec] = await Promise.all([pdfTask, workbookTask]);

    return { remote, pdf: pdfRec, workbook: workbookRec };
}

if (require.main === module) {
    main().catch(err => {
        console.log(JSON.stringify({ ok: false, error: err.message }));
        process.exit(1);
    });
}
module.exports = { cloudPublishTarget, publishProjectBatch };

