from src.datasets.irds_datasets_entities import (
    dbpedia_entity,
    fiqa_entity,
    msmarco_dl_entity,
    trec_covid_entity,
)

def load_dataset(config: dict):
    # Every added available dataset should be added here
    # Also to the load_config.py RunnerConfig in the list of Literals
    if config.benchmark.dataset_name == "dbpedia":
        return dbpedia_entity()
    elif config.benchmark.dataset_name == "fiqa":
        return fiqa_entity()
    elif config.benchmark.dataset_name == "trec_covid":
        return trec_covid_entity()
    elif config.benchmark.dataset_name == "msmarco_dl":
        return msmarco_dl_entity()

    else:
        raise ValueError(f"Unknown dataset: {config.benchmark.dataset_name}")
