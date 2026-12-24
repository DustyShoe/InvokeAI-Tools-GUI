# InvokeAI v7 Database Tool v1.2

A desktop application for InvokeAI database maintenance and PNG recompression.
This edition adapts the [InvokeAI-Tools](https://github.com/DustyShoe/InvokeAI-Tools)
maintenance scripts for InvokeAI v7 and brings them together in a desktop interface.

![InvokeAI v7 Database Tool v1.2 screenshot](docs/images/invokeai-v7-database-tool-v1.2.png)

## Getting started

Open the application and select your InvokeAI root directory, containing
`invokeai.yaml`. Choose an operation and review its settings. Hover over an
operation for a detailed explanation.

**Dry run** is enabled by default: it previews changes without applying them.
Restore and Recompress show the number of processed files and a progress bar.
The log shows results, skipped files, and errors. Right-click to copy selected
text or the entire log.

Stop InvokeAI before applying changes. Keep a backup of your database and images.
Restore creates database backups automatically; the board
conversion operations do not.

## Operations

- **Restore Images Database** — register missing images and recover embedded
  metadata and create missing WebP thumbnails. Existing records retain their
  board membership.
- **Move Images to Uploads** — reclassify images on the selected board as uploads.
- **Move Images to Media** — reclassify images on the selected board as regular
  gallery images.
- **Recompress PNG** — reduce PNG file sizes using compression level 9 without
  changing pixels. Smaller results replace the originals. The summary reports space freed in megabytes;
  Dry run reports potential savings.

- **Mark Unused Other Images (#10684)** — preview unused images in the
  `other` category and mark them as intermediates, including internal images. Close InvokeAI and its
  browser sessions before applying, then use InvokeAI Intermediates cleanup
  to reclaim space.
- **Delete Project** — select a project by name, owner and ID. Applying removes
  the project and its inbox and releases its other boards. Media records and
  files are kept.

Both maintenance operations create a SQLite backup before applying changes.

Board conversion requires an explicit board selection.

## Import a batch

For Restore, select **Import owner** below the root directory. Newly registered
images and import boards belong to that account. Existing records belonging to
another owner are skipped. Restore uses boards outside projects.

Use **Import to** to choose **Media** (the default) or **Uploads** for newly
registered images.

**Source folder** and **Import board** are optional.

Leave Source folder empty to scan the configured `outputs/images` directory.
Select a folder to process a particular batch. Files already inside
`outputs/images` stay in place. External files are copied and verified;
originals remain untouched.

Enter an Import board name to group newly registered images. An existing board
with that name is reused. Leave it empty to use the automatic daily boards:
`Import-date` and `No metadata-date`.

Identical destination files are reused. Files with conflicting contents are
skipped and reported in the log. Dry run previews copying and registration.

## Folder layouts

Restore supports flat, date, type, hash (UUID prefix), and mixed directory
layouts. Existing files keep their actual location. External copies follow the
folder layout configured in InvokeAI.

Nested files require a compatible database. If the database is lost, start
InvokeAI first to create a new one, then use Restore to register the images.

## Stopping an operation

**Stop** requests cancellation at a safe point. The current PNG or copy finishes
before processing stops. Completed file changes remain on disk.

Pending database changes are rolled back. A final save already in progress is
allowed to finish. Copies left after cancellation can be registered on the next
run. Wait for the operation to finish or stop before closing the application.

## License

MIT. Maintenance scripts originate from DustyShoe/InvokeAI-Tools; the original
copyright notice is preserved in LICENSE.
