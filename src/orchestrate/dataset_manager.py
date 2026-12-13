from src.datasets_definitions.irds_dbpedia_entity import dbpedia_entity

def load_dataset(config: dict):

    # Every added available dataset should be added here
    # Also to the load_config.py RunnerConfig in the list of Literals
    if config.runner.dataset_name == "dbpedia":
        return dbpedia_entity()
    else:
        raise ValueError(f"Unknown dataset: {config.runner.dataset_name}")
