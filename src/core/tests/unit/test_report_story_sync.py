from core.service.report_story_sync import ReportStorySyncService


def test_parse_story_ids():
    assert ReportStorySyncService.parse_story_ids(None) == []
    assert ReportStorySyncService.parse_story_ids("") == []
    assert ReportStorySyncService.parse_story_ids("  ") == []
    assert ReportStorySyncService.parse_story_ids("story-1, story-2 , ,story-3 ") == ["story-1", "story-2", "story-3"]
