-- A paper route is explicit; tape symbols never imply an execution chain.
ALTER TABLE strategies ADD COLUMN paper_execution_context_json TEXT;
