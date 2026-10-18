ALTER TABLE format_config ADD COLUMN IF NOT EXISTS default_output_filename VARCHAR(255); ALTER TABLE format_config ADD COLUMN IF NOT EXISTS default_references JSON;
