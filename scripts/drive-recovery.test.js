const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { createHash } = require('node:crypto');
const { GoogleDriveService, GOOGLE_DRIVE_CONFIG } = require('../google-drive.js');

function resolver(pdfs, books) {
    const service = {
        BASE_URL: 'https://drive.test',
        fileMetadata: async id => pdfs.find(file => file.id === id) || null,
        listFilesInFolder: async (folder, key) => {
            assert.equal(key, 'project_one');
            return folder === 'pdf' ? pdfs : books;
        },
        _fetchWithAuth: async () => new Response('%PDF-local-copy'),
    };
    const source = fs.readFileSync(path.join(__dirname, '../gdrive-sync-cli.js'), 'utf8').split('const AUTH_WRITE_URL')[0];
    const context = vm.createContext({
        require(name) {
            if (name === './google-drive.js') return { GOOGLE_DRIVE_CONFIG: { FOLDERS: { PDF: 'pdf', EXCEL_CSV: 'xlsx' } }, GoogleDriveService: service };
            if (name === './scripts/cloud-workbook.js') return {};
            return require(name);
        },
    });
    vm.runInContext(source + '\nthis.resolveTarget = cloudPublishTarget;', context);
    return context.resolveTarget;
}

const pdf = { id: 'pdf1', name: 'Plano.pdf', modifiedTime: 'v1', parents: ['pdf'], appProperties: { associationKey: 'project_one' } };

test('missing Excel still resolves the original PDF for local recovery', async () => {
    const result = await resolver([pdf], [])('pdf1');
    assert.equal(result.excelId, null);
    assert.equal(result.projectKey, 'project_one');
    assert.equal(result.pdfVersion, 'v1');
});

test('missing PDF is distinguished from a missing Excel', async () => {
    assert.equal(await resolver([], [])('pdf1'), null);
});

test('ambiguous Excel matches block recovery', async () => {
    const book = { id: 'excel1', name: 'Plano.xlsx', appProperties: { associationKey: 'project_one' } };
    await assert.rejects(resolver([pdf], [book, { ...book, id: 'excel2' }])('pdf1'), /asociación del Excel/);
});

test('recovery creates a new Excel with the same association', async () => {
    const uploads = [];
    const service = {
        ...GoogleDriveService,
        listFilesInFolder: async () => [],
        _fetchWithAuth: async (url, options) => {
            uploads.push({ url, ...options });
            return { ok: true, json: async () => ({ id: 'new-excel', name: 'Plano.xlsx', modifiedTime: 'v2' }) };
        },
    };
    const result = await service.upsertFileToProjectFolder({ fileName: 'Plano.xlsx', content: Buffer.from('local-xlsx'),
        associationKey: 'project_one', localRecordKey: 'project_one_xlsx', driveTarget: { missing: true } });
    assert.equal(result.action, 'created');
    assert.equal(uploads[0].method, 'POST');
    const uploadBody = Buffer.isBuffer(uploads[0].body) ? uploads[0].body.toString('utf8') : uploads[0].body;
    assert.match(uploadBody, /"associationKey":"project_one"/);
    assert.ok(Buffer.isBuffer(uploads[0].body) ? uploads[0].body.includes(Buffer.from('local-xlsx')) : /bG9jYWwteGxzeA==/.test(uploadBody));
});

test('recovery refuses to overwrite an Excel recreated by another device', async () => {
    const service = {
        ...GoogleDriveService,
        listFilesInFolder: async () => [{ id: 'other-excel', appProperties: { associationKey: 'project_one' } }],
        _fetchWithAuth: async () => { throw new Error('Unexpected upload'); },
    };
    await assert.rejects(service.upsertFileToProjectFolder({ fileName: 'Plano.xlsx', content: Buffer.from('local'),
        associationKey: 'project_one', driveTarget: { missing: true } }), /recreado en Drive desde otro equipo/);
});

test('explicit forced save replaces a newer Excel at the same Drive ID', async () => {
    const uploads = [];
    const service = {
        ...GoogleDriveService,
        fileMetadata: async () => ({ id: 'original-excel', modifiedTime: 'newer',
            parents: [GOOGLE_DRIVE_CONFIG.FOLDERS.EXCEL_CSV], appProperties: { associationKey: 'project_one' } }),
        _fetchWithAuth: async (url, options) => {
            uploads.push({ url, ...options });
            return { ok: true, json: async () => ({ id: 'original-excel', name: 'Plano.xlsx', modifiedTime: 'saved' }) };
        },
    };
    const result = await service.upsertFileToProjectFolder({ fileName: 'Plano.xlsx', content: Buffer.from('local-correct'),
        associationKey: 'project_one', driveTarget: { id: 'original-excel', modifiedTime: 'older', force: true } });
    assert.equal(result.action, 'updated');
    assert.equal(uploads[0].method, 'PATCH');
    assert.match(uploads[0].url, /files\/original-excel\?/);
    const patchBody = Buffer.isBuffer(uploads[0].body) ? uploads[0].body.toString('utf8') : uploads[0].body;
    assert.ok(Buffer.isBuffer(uploads[0].body) ? uploads[0].body.includes(Buffer.from('local-correct')) : /bG9jYWwtY29ycmVjdA==/.test(patchBody));
});

test('an identical published PDF reuses its ID and only patches its name', async () => {
    const content = Buffer.from('%PDF-original');
    const file = { ...pdf, parents: [GOOGLE_DRIVE_CONFIG.FOLDERS.PDF], version: '8',
        sha256Checksum: createHash('sha256').update(content).digest('hex') };
    const calls = [];
    const service = {
        ...GoogleDriveService,
        fileMetadata: async id => {
            assert.equal(id, file.id);
            return file;
        },
        listFilesInFolder: async () => assert.fail('Unexpected folder listing'),
        _fetchWithAuth: async (url, options) => {
            calls.push(url);
            assert.match(url, /\/drive\/v3\/files\/pdf1\?/);
            assert.equal(options.method, 'PATCH');
            assert.deepEqual(JSON.parse(options.body), {name: 'Renombrado.pdf'});
            return {ok: true, json: async () => ({...file, name: 'Renombrado.pdf', version: '9'})};
        },
    };
    const args = {fileName: file.name, content, associationKey: 'project_one',
        driveTarget: {id: file.id, modifiedTime: file.modifiedTime}};
    const reused = await service.upsertFileToProjectFolder(args);
    assert.equal(reused.action, 'reused');
    assert.equal(reused.drive_file_id, file.id);
    assert.equal(calls.length, 0);
    const renamed = await service.upsertFileToProjectFolder({...args, fileName: 'Renombrado.pdf'});
    assert.equal(renamed.action, 'reused');
    assert.equal(renamed.drive_version, '9');
    assert.equal(calls.length, 1);
});

test('a different PDF still uploads its bytes to the validated original ID', async () => {
    const file = { ...pdf, parents: [GOOGLE_DRIVE_CONFIG.FOLDERS.PDF], sha256Checksum: 'different' };
    const content = Buffer.from('%PDF-updated');
    const service = {
        ...GoogleDriveService,
        fileMetadata: async () => file,
        _fetchWithAuth: async (url, options) => {
            assert.match(url, /\/upload\/drive\/v3\/files\/pdf1\?/);
            assert.equal(options.method, 'PATCH');
            assert.ok(Buffer.isBuffer(options.body) ? options.body.includes(content) : options.body.includes(content.toString('base64')));
            return {ok: true, json: async () => file};
        },
    };
    const result = await service.upsertFileToProjectFolder({fileName: file.name, content,
        associationKey: 'project_one', driveTarget: {id: file.id, modifiedTime: file.modifiedTime}});
    assert.equal(result.action, 'updated');
});

test('publishProjectBatch skips PDF bytes upload when SHA-256 and title match and requires fallback on drift', async () => {
    const crypto = require('node:crypto');
    const fs = require('node:fs');
    const path = require('node:path');
    const { publishProjectBatch } = require('../gdrive-sync-cli');
    const { readMetadata } = require('./cloud-workbook');

    const pdfBytes = Buffer.from('%PDF-batch-test');
    const pdfSha = crypto.createHash('sha256').update(pdfBytes).digest('hex');
    const workbookBytes = fs.readFileSync(path.join(__dirname, '../mobileApp/data/motor-template.xlsx'));
    const manifestData = { name: 'Plano Batch', markers: [] };
    const calls = [];
    const remote = {
        id: 'drv-pdf-1',
        name: 'Plano Batch - 2026-12-14_10-00-00.pdf',
        projectKey: 'project_batch_1',
        pdfVersion: '2026-12-14T10:00:00Z',
        pdfRevision: '1',
        pdfChecksum: pdfSha,
        excelId: 'drv-xlsx-1',
        excelName: 'Plano Batch - 2026-12-14_10-00-00.xlsx',
        date: '2026-12-14T10:00:01Z',
    };
    const fakeDrive = {
        upsertFileToProjectFolder: async (opts) => {
            calls.push(opts);
            return {
                drive_file_id: 'drv-xlsx-1',
                modified_time: '2026-12-14T10:05:00Z',
                drive_version: '2',
                sha256_checksum: crypto.createHash('sha256').update(opts.content).digest('hex'),
                action: 'updated',
            };
        },
    };
    const res = await publishProjectBatch({
        shared: true,
        pdfId: 'drv-pdf-1',
        expectedExcelId: 'drv-xlsx-1',
        associationKey: 'project_batch_1',
        pdfName: 'Plano Batch - 2026-12-14_10-05-00.pdf',
        workbookName: 'Plano Batch - 2026-12-14_10-05-00.xlsx',
        pdfSha256: pdfSha,
        workbookBytes,
        manifestData,
    }, { driveService: fakeDrive, resolveTarget: async () => remote });

    assert.equal(res.pdf.action, 'reused');
    assert.equal(calls.length, 1);
    assert.deepEqual(await readMetadata(calls[0].content, pdfBytes, 'project_batch_1'), manifestData);

    await assert.rejects(
        publishProjectBatch({
            shared: true,
            pdfId: 'drv-pdf-1',
            associationKey: 'project_batch_1',
            pdfName: 'Plano Batch.pdf',
            workbookName: 'Plano Batch.xlsx',
            pdfSha256: '0'.repeat(64),
            workbookBytes,
            manifestData,
        }, { driveService: fakeDrive, resolveTarget: async () => remote }),
        /FALLBACK_PDF_UPLOAD_REQUIRED/,
    );
});

test('forced recovery updates an Excel recreated since the initial lookup', async () => {
    const service = {
        ...GoogleDriveService,
        listFilesInFolder: async () => [{ id: 'recreated-excel', appProperties: { associationKey: 'project_one' } }],
        _fetchWithAuth: async (url, options) => {
            assert.equal(options.method, 'PATCH');
            assert.match(url, /files\/recreated-excel\?/);
            return { ok: true, json: async () => ({ id: 'recreated-excel', name: 'Plano.xlsx' }) };
        },
    };
    const result = await service.upsertFileToProjectFolder({ fileName: 'Plano.xlsx', content: Buffer.from('local-correct'),
        associationKey: 'project_one', driveTarget: { missing: true, force: true } });
    assert.equal(result.action, 'updated');
});

test('deleteFileFromFolder permanently deletes files via HTTP DELETE instead of Drive trash', async () => {
    const calls = [];
    const service = {
        ...GoogleDriveService,
        _fetchWithAuth: async (url, options) => {
            calls.push({ url, options });
            return { ok: true, status: 204 };
        },
    };
    const result = await service.deleteFileFromFolder({ folderId: 'pdf', driveFileId: 'drv-1' });
    assert.equal(result.deleted, true);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].options.method, 'DELETE');
});

test('deleteFileFromFolder never deletes by filename or mismatched projectKey', async () => {
    const calls = [];
    const files = [
        { id: 'drv-a', name: 'MOTORES VTI.pdf', appProperties: { associationKey: 'project_' + 'a'.repeat(32), localRecordKey: 'local_pdf_1' } },
        { id: 'drv-b', name: 'MOTORES VTI.pdf', appProperties: { associationKey: 'project_' + 'b'.repeat(32), localRecordKey: 'local_pdf_1' } },
    ];
    const service = {
        ...GoogleDriveService,
        listFilesInFolder: async () => files,
        _fetchWithAuth: async (url, options) => {
            calls.push({ url, options });
            return { ok: true, status: 200, json: async () => ({ trashed: true }) };
        },
    };
    const noId = await service.deleteFileFromFolder({ folderId: 'pdf', fileName: 'MOTORES VTI.pdf' });
    assert.equal(noId.deleted, false);
    assert.equal(noId.reason, 'missing_identifier');
    assert.equal(calls.length, 0);

    const byKey = await service.deleteFileFromFolder({
        folderId: 'pdf',
        projectKey: 'project_' + 'a'.repeat(32),
        localRecordKey: 'local_pdf_1',
    });
    assert.equal(byKey.deleted, true);
    assert.deepEqual(byKey.driveFileIds, ['drv-a']);
    assert.equal(calls.length, 1);
    assert.match(calls[0].url, /\/files\/drv-a$/);
});

test('publishProjectBatch uploads PDF and Excel concurrently for new plans', async () => {
    const crypto = require('node:crypto');
    const fs = require('node:fs');
    const path = require('node:path');
    const { publishProjectBatch } = require('../gdrive-sync-cli');

    const pdfBytes = Buffer.from('%PDF-parallel-test');
    const pdfSha = crypto.createHash('sha256').update(pdfBytes).digest('hex');
    const workbookBytes = fs.readFileSync(path.join(__dirname, '../mobileApp/data/motor-template.xlsx'));
    const started = [];
    let releaseBoth;
    const gate = new Promise(resolve => { releaseBoth = resolve; });

    const fakeDrive = {
        upsertFileToProjectFolder: async (opts) => {
            started.push(opts.fileName);
            if (started.length === 2) releaseBoth();
            await gate;
            return {
                drive_file_id: opts.fileName.endsWith('.pdf') ? 'new-pdf-id' : 'new-xlsx-id',
                name: opts.fileName,
                modified_time: '2026-12-23T05:00:00Z',
                drive_version: '1',
                sha256_checksum: crypto.createHash('sha256').update(opts.content).digest('hex'),
                action: 'created',
            };
        },
    };

    const result = await Promise.race([
        publishProjectBatch({
            shared: false,
            associationKey: 'project_' + 'c'.repeat(32),
            pdfName: 'Nuevo.pdf',
            workbookName: 'Nuevo.xlsx',
            pdfBytes,
            pdfSha256: pdfSha,
            workbookBytes,
            manifestData: { name: 'Nuevo', markers: [] },
        }, { driveService: fakeDrive }),
        new Promise((_, reject) => setTimeout(() => reject(new Error('Uploads were sequential instead of concurrent')), 1500)),
    ]);

    assert.equal(started.length, 2);
    assert.deepEqual(started.slice().sort(), ['Nuevo.pdf', 'Nuevo.xlsx']);
    assert.equal(result.pdf.drive_file_id, 'new-pdf-id');
    assert.equal(result.workbook.drive_file_id, 'new-xlsx-id');
});

test('upsertFileToProjectFolder scopes Drive lookup to project_<32hex> associationKey', async () => {
    const projectKey = 'project_' + 'd'.repeat(32);
    const seenKeys = [];
    const service = {
        ...GoogleDriveService,
        listFilesInFolder: async (folderId, associationKey) => {
            seenKeys.push(associationKey);
            return [];
        },
        _fetchWithAuth: async () => ({
            ok: true,
            json: async () => ({ id: 'created-id', name: 'Plano.pdf', modifiedTime: 'v1' }),
        }),
    };
    await service.upsertFileToProjectFolder({
        fileName: 'Plano.pdf',
        content: Buffer.from('%PDF-scoped'),
        associationKey: projectKey,
        localRecordKey: projectKey,
    });
    assert.deepEqual(seenKeys, [projectKey]);
});

test('GoogleDriveAuth.refreshAccessToken coalesces concurrent refreshes into one request', async () => {
    const { GoogleDriveAuth } = require('../google-drive.js');
    const oldFetch = global.fetch;
    const oldLoad = GoogleDriveAuth._loadNodeTokenFile;
    const oldSave = GoogleDriveAuth._saveNodeTokenFile;
    const oldRefresh = GOOGLE_DRIVE_CONFIG.REFRESH_TOKEN;
    let fetchCount = 0;
    try {
        GoogleDriveAuth._loadNodeTokenFile = () => {};
        GoogleDriveAuth._saveNodeTokenFile = () => {};
        GoogleDriveAuth._refreshPromise = null;
        GOOGLE_DRIVE_CONFIG.REFRESH_TOKEN = 'test-refresh-token';
        global.fetch = async () => {
            fetchCount += 1;
            await new Promise(resolve => setTimeout(resolve, 25));
            return { ok: true, json: async () => ({ access_token: 'fresh-access-token' }) };
        };
        const [a, b] = await Promise.all([
            GoogleDriveAuth.refreshAccessToken(),
            GoogleDriveAuth.refreshAccessToken(),
        ]);
        assert.equal(a, 'fresh-access-token');
        assert.equal(b, 'fresh-access-token');
        assert.equal(fetchCount, 1);
    } finally {
        global.fetch = oldFetch;
        GoogleDriveAuth._loadNodeTokenFile = oldLoad;
        GoogleDriveAuth._saveNodeTokenFile = oldSave;
        GoogleDriveAuth._refreshPromise = null;
        GOOGLE_DRIVE_CONFIG.REFRESH_TOKEN = oldRefresh;
    }
});

test('upsertFileToProjectFolder reuses driveTarget.knownFile without calling fileMetadata again', async () => {
    const file = {
        id: 'known-xlsx-1',
        name: 'Plano.xlsx',
        modifiedTime: 'v1',
        parents: [GOOGLE_DRIVE_CONFIG.FOLDERS.EXCEL_CSV],
        appProperties: { associationKey: 'project_one' },
    };
    let metadataCalls = 0;
    const service = {
        ...GoogleDriveService,
        fileMetadata: async () => {
            metadataCalls += 1;
            return file;
        },
        _fetchWithAuth: async () => ({
            ok: true,
            json: async () => ({ ...file, modifiedTime: 'v2' }),
        }),
    };
    const reused = await service.upsertFileToProjectFolder({
        fileName: 'Plano.xlsx',
        content: Buffer.from('updated-xlsx'),
        associationKey: 'project_one',
        driveTarget: { id: file.id, modifiedTime: 'v1', force: true, knownFile: file },
    });
    assert.equal(reused.action, 'updated');
    assert.equal(metadataCalls, 0);

    await service.upsertFileToProjectFolder({
        fileName: 'Plano.xlsx',
        content: Buffer.from('updated-xlsx-2'),
        associationKey: 'project_one',
        driveTarget: { id: file.id, modifiedTime: 'v1', force: true },
    });
    assert.equal(metadataCalls, 1);
});

test('attachMetadata stores xl/media images with STORE and keeps readMetadata verification intact', async () => {
    const crypto = require('node:crypto');
    const JSZip = require('../mobileApp/static/mobileApp/vendor/jszip.min.js');
    const { attachMetadata, readMetadata } = require('./cloud-workbook');

    const sourceZip = new JSZip();
    sourceZip.file('[Content_Types].xml', '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>');
    sourceZip.file('xl/_rels/workbook.xml.rels', '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"></Relationships>');
    sourceZip.file('xl/worksheets/sheet1.xml', '<worksheet>' + 'x'.repeat(2000) + '</worksheet>');
    sourceZip.file('xl/media/photo.png', Buffer.alloc(4096, 42));
    const rawXlsx = await sourceZip.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
    const pdf = Buffer.from('%PDF-1.7-media-test');
    const projectKey = 'project_' + 'm'.repeat(32);
    const manifest = {
        format: 'motor-plan-project', version: 3, kind: 'pdf', name: 'ConImagen.pdf',
        markers: [], sheets: [{ name: 'Sheet1', is_listing: false, is_primary: false, is_protected: false, listing_order: 0 }],
    };

    const packed = await attachMetadata(rawXlsx, manifest, crypto.createHash('sha256').update(pdf).digest('hex'), projectKey);
    const outZip = await JSZip.loadAsync(packed);
    assert.equal(outZip.file('xl/media/photo.png')._data.compressedSize, 4096);
    assert.equal(outZip.file('xl/media/photo.png')._data.uncompressedSize, 4096);
    assert.ok(outZip.file('xl/worksheets/sheet1.xml')._data.compressedSize < 500);
    const parsed = await readMetadata(packed, pdf, projectKey);
    assert.deepEqual(parsed, manifest);
});
